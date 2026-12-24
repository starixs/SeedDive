import AppKit
import FreefallCore
import SwiftUI

/// Transparent panel covering one screen at screen-saver level. Click-through
/// everywhere except over a pill (stop, cancel, now): `OverlayController`
/// turns mouse events on only while the pointer is over one. Never activates
/// StarDive. `sharingType = .none` keeps overlays invisible to screen sharing,
/// system recording, and model captures (preventing self-capture contamination).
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
        sharingType = .none
        collectionBehavior = [.canJoinAllSpaces, .stationary, .fullScreenAuxiliary, .ignoresCycle]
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

/// The borderless panel already covers a display. Its SwiftUI content uses
/// that full rectangle, so it must not add insets or size the panel in turn.
class OverlayHostingView<Content: View>: NSHostingView<Content> {
    required init(rootView: Content) {
        super.init(rootView: rootView)
        sizingOptions = []
        safeAreaRegions = []
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { nil }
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

/// Everything drawn on one screen: ink, guidance, bubble and pill.
struct OverlayRootView: View {
    @ObservedObject var model: BuddyModel
    /// Quartz origin of this screen (global points, top-left).
    let origin: CGPoint
    let size: CGSize
    var safeRect: CGRect? = nil
    var displays: [CGRect] = []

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
            if model.showsPointer && screen.insetBy(dx: -30, dy: -30).contains(tip) {
                Group {
                    if model.islandMode {
                        LandingPointer()
                    } else {
                        GuidePointer(state: model.state, micLevel: model.micLevel, time: pose.time, breath: pose.breath,
                                     burst: model.burstStart.map { pose.time - $0 })
                    }
                }
                    .position(x: tip.x + 11 + (model.islandMode ? 0 : pose.shake), y: tip.y + 11)
                    .allowsHitTesting(false)
            }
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
                let localClip = ink.clip?.map { $0.offsetBy(dx: -origin.x, dy: -origin.y) }
                if let localClip, ink.shape != "label" {
                    var p = Path()
                    for w in localClip { p.addRect(w) }
                    c.clip(to: p)
                }
                switch ink.shape {
                case "circle":
                    // Thin small circles from the inside to preserve the target and the outside edge.
                    let width = min(2.5, max(1, min(r.width, r.height) / 16))
                    let inset = (width - 2.5) / 2
                    let path = Path(ellipseIn: r.insetBy(dx: inset, dy: inset))
                    c.stroke(path, with: .color(ink.color), lineWidth: width)
                case "highlight":
                    let p = Path(roundedRect: r.insetBy(dx: -3, dy: -3), cornerRadius: 10)
                    c.fill(p, with: .color(ink.color.opacity(0.085)))
                    c.stroke(p, with: .color(ink.color), lineWidth: 2.5)
                case "line":
                    guard let e = ink.end else { continue }
                    var path = Path()
                    path.move(to: r.origin)
                    for p in ink.intermediatePoints {
                        path.addLine(to: CGPoint(x: p.x - origin.x, y: p.y - origin.y))
                    }
                    path.addLine(to: CGPoint(x: e.x - origin.x, y: e.y - origin.y))
                    c.stroke(path, with: .color(ink.color), style: StrokeStyle(lineWidth: 2.5, lineCap: .round, lineJoin: .round))
                case "arrow":
                    guard let e = ink.end else { continue }
                    Self.arrow(&c, from: r.origin, to: CGPoint(x: e.x - origin.x, y: e.y - origin.y), color: ink.color)
                case "label":
                    Self.label(&c, ink.text ?? "", near: r, size: size, color: ink.color)
                case "text":
                    if let tone = ink.calloutTone {
                        Self.callout(&c, ink.text ?? "", anchor: CGPoint(x: r.midX, y: r.midY),
                                     canvas: CGRect(origin: .zero, size: size), clip: localClip, color: tone.color)
                    } else {
                        c.draw(c.resolve(Text(ink.text ?? "").font(Theme.Typography.headline).foregroundColor(ink.color)),
                               at: CGPoint(x: r.midX, y: r.midY))
                    }
                default:  // rect (inspect)
                    c.stroke(Path(roundedRect: r, cornerRadius: 10), with: .color(ink.color),
                             style: StrokeStyle(lineWidth: 2, lineCap: .round, dash: [10, 5]))
                }
                if let text = ink.text, !text.isEmpty, ["rect", "circle", "arrow"].contains(ink.shape) {
                    let anchor = ink.end.map { CGRect(x: $0.x - origin.x, y: $0.y - origin.y, width: 0, height: 0) } ?? r
                    Self.label(&c, text, near: anchor, size: size, color: ink.color)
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

    struct CalloutLayout: Equatable {
        let dot: CGPoint
        let card: CGRect
        let text: CGRect
        let leader: (CGPoint, CGPoint)?
        let fontSize: CGFloat
        let narrow: Bool
        static func == (a: Self, b: Self) -> Bool {
            a.dot == b.dot && a.card == b.card && a.text == b.text && a.fontSize == b.fontSize
                && a.narrow == b.narrow && a.leader?.0 == b.leader?.0 && a.leader?.1 == b.leader?.1
        }
    }

    static func calloutContainer(anchor: CGPoint, canvas: CGRect, clip: [CGRect]?) -> CGRect? {
        guard canvas.width > 1, canvas.height > 1 else { return nil }
        guard let clip else {
            return (anchor.x >= canvas.minX && anchor.x <= canvas.maxX
                && anchor.y >= canvas.minY && anchor.y <= canvas.maxY) ? canvas : nil
        }
        return clip.map { $0.intersection(canvas) }
            .first { !$0.isNull && $0.width > 1 && $0.height > 1 && $0.insetBy(dx: -0.5, dy: -0.5).contains(anchor) }
    }

    static func calloutLayout(
        anchor: CGPoint,
        container: CGRect,
        measure: (_ fontSize: CGFloat, _ maxWidth: CGFloat, _ maxHeight: CGFloat) -> CGSize
    ) -> CalloutLayout? {
        let minDim = min(container.width, container.height)
        let margin: CGFloat = minDim >= 140 ? 8 : max(2, floor(minDim * 0.05))
        let safe = container.insetBy(dx: margin, dy: margin)
        guard safe.width >= 24, safe.height >= 20 else { return nil }
        func clamp(_ v: CGFloat, _ lo: CGFloat, _ hi: CGFloat) -> CGFloat { hi < lo ? lo : min(max(v, lo), hi) }

        let narrow = safe.width < 168 || safe.height < 78
        let fontSize: CGFloat = narrow ? (safe.width < 110 || safe.height < 54 ? 10.5 : 11.5) : 12.5
        let padL: CGFloat = narrow ? 8 : 13, padR: CGFloat = narrow ? 6 : 10, padV: CGFloat = narrow ? 4 : 7
        let padH = padL + padR, dotR: CGFloat = narrow ? 2.5 : 3.5
        let gap: CGFloat = narrow ? max(7, min(12, min(safe.width, safe.height) * 0.14)) : 16
        let dot = CGPoint(
            x: container.width > (dotR + 1) * 2 ? clamp(anchor.x, container.minX + dotR + 1, container.maxX - dotR - 1) : container.midX,
            y: container.height > (dotR + 1) * 2 ? clamp(anchor.y, container.minY + dotR + 1, container.maxY - dotR - 1) : container.midY
        )
        // Allow two full-width characters in a narrow window. Never cover the target to fit more.
        let minW = padH + (narrow ? ceil(fontSize * 2) : 24)
        let minH = padV * 2 + ceil(fontSize * 1.25)
        let maxW = min(248, safe.width), maxH = min(180, safe.height)

        func fitCard(_ limW: CGFloat, _ limH: CGFloat) -> (size: CGSize, truncated: Bool) {
            let tw = max(1, limW - padH), th = max(1, limH - padV * 2)
            let full = measure(fontSize, tw, max(th, 600)), fit = measure(fontSize, tw, th)
            return (CGSize(width: min(limW, max(minW, ceil(fit.width) + 1 + padH)),
                           height: min(limH, max(minH, ceil(fit.height) + 1 + padV * 2))),
                    ceil(full.height) > th + 1)
        }

        var best: (rect: CGRect, truncated: Bool, textW: CGFloat, area: CGFloat, order: Int)?
        for g in (gap > 5 ? [gap, max(4, dotR + 2)] : [gap]) {
            let boxes = [
                CGRect(x: dot.x + g, y: safe.minY, width: safe.maxX - dot.x - g, height: safe.height),
                CGRect(x: safe.minX, y: safe.minY, width: dot.x - g - safe.minX, height: safe.height),
                CGRect(x: safe.minX, y: dot.y + g, width: safe.width, height: safe.maxY - dot.y - g),
                CGRect(x: safe.minX, y: safe.minY, width: safe.width, height: dot.y - g - safe.minY),
            ]
            for (order, box) in boxes.enumerated() where box.width >= minW && box.height >= minH {
                let m = fitCard(min(maxW, box.width), min(maxH, box.height))
                let x = order == 0 ? box.minX : order == 1 ? box.maxX - m.size.width : clamp(dot.x - m.size.width / 2, box.minX, box.maxX - m.size.width)
                let y = order == 2 ? box.minY : order == 3 ? box.maxY - m.size.height : clamp(dot.y - m.size.height / 2, box.minY, box.maxY - m.size.height)
                let rect = CGRect(origin: CGPoint(x: x, y: y), size: m.size)
                let textW = max(1, rect.width - padH), area = box.width * box.height
                let wins: Bool = if let cur = best {
                    if cur.truncated != m.truncated { !m.truncated }
                    else if !m.truncated { rect.width > cur.rect.width + 12 || (abs(rect.width - cur.rect.width) <= 12 && order < cur.order) }
                    else if (cur.textW >= 48) != (textW >= 48) { textW >= 48 }
                    else { area > cur.area }
                } else { true }
                if wins { best = (rect, m.truncated, textW, area, order) }
            }
            if best?.truncated == false { break }
        }

        guard let raw = best?.rect else {
            return CalloutLayout(dot: dot, card: .null, text: .null, leader: nil, fontSize: fontSize, narrow: narrow)
        }
        let card = CGRect(
            x: clamp(raw.minX.rounded(.toNearestOrAwayFromZero), safe.minX, safe.maxX - raw.width),
            y: clamp(raw.minY.rounded(.toNearestOrAwayFromZero), safe.minY, safe.maxY - raw.height),
            width: min(raw.width, safe.width), height: min(raw.height, safe.height)
        )
        let r = min(narrow ? 6 : 8, min(card.width, card.height) / 2)
        let target = dot.x < card.minX ? CGPoint(x: card.minX + 1, y: clamp(dot.y, card.minY + r, card.maxY - r))
            : dot.x > card.maxX ? CGPoint(x: card.maxX - 1, y: clamp(dot.y, card.minY + r, card.maxY - r))
            : dot.y < card.minY ? CGPoint(x: clamp(dot.x, card.minX + r, card.maxX - r), y: card.minY + 1)
            : dot.y > card.maxY ? CGPoint(x: clamp(dot.x, card.minX + r, card.maxX - r), y: card.maxY - 1) : dot
        let dist = hypot(target.x - dot.x, target.y - dot.y)
        let leader: (CGPoint, CGPoint)? = dist > dotR + 2
            ? (CGPoint(x: dot.x + (target.x - dot.x) / dist * (dotR + 1),
                       y: dot.y + (target.y - dot.y) / dist * (dotR + 1)), target) : nil
        return CalloutLayout(
            dot: dot, card: card,
            text: CGRect(x: card.minX + padL, y: card.minY + padV, width: max(1, card.width - padH), height: max(1, card.height - padV * 2)),
            leader: leader, fontSize: fontSize, narrow: narrow
        )
    }

    static func callout(_ c: inout GraphicsContext, _ text: String, anchor: CGPoint,
                        canvas: CGRect, clip: [CGRect]?, color: Color) {
        guard !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              let container = calloutContainer(anchor: anchor, canvas: canvas, clip: clip) else { return }
        var cached: (CGFloat, GraphicsContext.ResolvedText)?
        func resolved(_ size: CGFloat) -> GraphicsContext.ResolvedText {
            if let cached, cached.0 == size { return cached.1 }
            let font = size == 12.5 ? Theme.Typography.callout.weight(.medium) : Font.system(size: size, weight: .medium)
            let t = c.resolve(Text(text).font(font).foregroundColor(Theme.Palette.ink))
            cached = (size, t)
            return t
        }
        guard let l = calloutLayout(anchor: anchor, container: container, measure: {
            resolved($0).measure(in: CGSize(width: $1, height: $2))
        }) else { return }

        if let (start, end) = l.leader {
            var line = Path(); line.move(to: start); line.addLine(to: end)
            c.stroke(line, with: .color(Theme.Palette.surface.opacity(0.85)), style: StrokeStyle(lineWidth: 3.2, lineCap: .round))
            c.stroke(line, with: .color(color), style: StrokeStyle(lineWidth: 1.6, lineCap: .round, dash: [4, 3]))
        }
        let dotR: CGFloat = l.narrow ? 2.5 : 3.5
        let dotPath = Path(ellipseIn: CGRect(x: l.dot.x - dotR, y: l.dot.y - dotR, width: dotR * 2, height: dotR * 2))
        c.stroke(dotPath, with: .color(Theme.Palette.surface), lineWidth: 2)
        c.fill(dotPath, with: .color(color))

        guard !l.card.isNull else { return }
        let radius: CGFloat = l.narrow ? 6 : 8
        let cardPath = Path(roundedRect: l.card, cornerRadius: radius)
        c.fill(cardPath, with: .color(Theme.Palette.surface))
        var accent = c; accent.clip(to: cardPath)
        accent.fill(Path(CGRect(x: l.card.minX, y: l.card.minY, width: l.narrow ? 2.5 : 3.5, height: l.card.height)), with: .color(color))
        let hi = Theme.Accessibility.increaseContrast
        c.stroke(Path(roundedRect: l.card.insetBy(dx: 0.5, dy: 0.5), cornerRadius: max(1, radius - 0.5)),
                 with: .color(hi ? color : Theme.Palette.hairlineStrong), lineWidth: hi ? 1.2 : 1)
        var textCtx = c; textCtx.clip(to: Path(l.text))
        textCtx.draw(resolved(l.fontSize), in: l.text)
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
                let timer = c.countdown(at: time)
                DecisionBar(summary: c.summary, remaining: timer.remaining, total: c.total, hovering: timer.paused, availableWidth: room,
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
        drawing.show()
        rebuild()
        model.onNeedsDisplay = { [weak self] in self?.schedule(interval: 1.0 / 60) }
        lastPointer = Displays.pointer
        lastPointerMovedAt = BuddyModel.now
        schedule(interval: 1.0 / 60)
        if observer == nil {
            observer = NotificationCenter.default.addObserver(
                forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main
            ) { [weak self] _ in
                self?.drawing.rebuild()
                self?.rebuild()
            }
        }
    }

    private func schedule(interval: TimeInterval) {
        guard timer == nil || abs(timerInterval - interval) > 0.001 else { return }
        timer?.invalidate()
        timerInterval = interval
        let t = Timer(timeInterval: interval, repeats: true) { [weak self] _ in self?.step() }
        t.tolerance = interval >= 0.1 ? 0.1 : 0.002
        RunLoop.main.add(t, forMode: .common)
        timer = t
    }

    public func hide() {
        timer?.invalidate()
        timer = nil
        timerInterval = 0
        lastPublishedPill = nil
        panels.forEach { $0.orderOut(nil) }
        OwnWindows.setTakingClicks([])
        drawing.hide()
    }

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
        panels = screens.map { screen in
            let id = (screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber)?.uint32Value ?? CGMainDisplayID()
            let p = OverlayPanel(screen: screen, displayID: id)
            let b = CGDisplayBounds(id)
            let visible = screen.visibleFrame
            let safe = CGRect(x: visible.minX - screen.frame.minX, y: screen.frame.maxY - visible.maxY,
                              width: visible.width, height: visible.height)
            let host = OverlayHostingView(rootView: OverlayRootView(model: model, origin: b.origin, size: b.size, safeRect: safe, displays: frames))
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
        let idle = model.isIdleStatic && drawing.store.items.isEmpty && model.pillRect == nil
        let tracksPointer = !islandMode && model.showsPointer && model.followPointer
        let pointerMoved = tracksPointer && (abs(pointer.x - lastPointer.x) > 0.5 || abs(pointer.y - lastPointer.y) > 0.5)
        if pointerMoved {
            lastPointer = pointer
            lastPointerMovedAt = now
        }
        if !idle || pointerMoved || (tracksPointer && now - lastPointerMovedAt < 0.6) {
            model.advance(pointer: pointer, now: now)
            if !drawing.store.items.isEmpty { drawing.step(pointer: pointer, now: now) }
            schedule(interval: 1.0 / 60)
        } else {
            // Keep idle polling light so an unused overlay does not burn 60 Hz or 12 Hz SwiftUI redraws.
            let breathes = model.showsPointer && !islandMode && !Theme.Motion.reduce
            let restingRate: TimeInterval = breathes ? 1.0 / 12 : 0.25
            if breathes { model.advance(pointer: pointer, now: now) }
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
