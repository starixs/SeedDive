import AppKit
import FreefallCore
import SwiftUI

/// Sizes shared by the renderer and the click test, so a click lands on what
/// is drawn.
enum DrawMetrics {
    static let labelFont = NSFont.systemFont(ofSize: 12.5, weight: .semibold)
    static let textFont = NSFont.systemFont(ofSize: 15, weight: .semibold)
    static let cardFont = NSFont.systemFont(ofSize: 12.5, weight: .regular)
    static let badge: CGFloat = 26
    static let close: CGFloat = 18
    static let cardWidth: CGFloat = 260
    static let answerWidth: CGFloat = 380
    static let answerMaxHeight: CGFloat = 420
    /// SeedDive’s two arcs mark every text annotation,
    /// so no drawn word passes for the system's or another app's. Its width
    /// with the gap after it.
    static let mark: CGFloat = 16
    static let markSpan: CGFloat = 21
    /// The "SeedDive" header line on note and answer cards.
    static let cardHeader: CGFloat = 25

    static func textSize(_ s: String, font: NSFont, width: CGFloat = 1000) -> CGSize {
        let r = (s as NSString).boundingRect(with: CGSize(width: width, height: 2000),
                                             options: [.usesLineFragmentOrigin, .usesFontLeading],
                                             attributes: [.font: font])
        return CGSize(width: ceil(r.width), height: ceil(r.height))
    }

    /// A label pill's frame, its top centred under `anchor` (global points).
    static func labelRect(_ text: String, icon: String?, at anchor: CGPoint, in bounds: CGRect? = nil) -> CGRect {
        let t = textSize(text, font: labelFont, width: 280)
        let w = t.width + 20 + markSpan + (icon == nil ? 0 : 18), h = max(27, t.height + 10)
        var rect = CGRect(x: anchor.x - w / 2, y: anchor.y, width: w, height: h)
        if let screen = bounds {
            rect.origin.x = max(screen.minX + 6, min(rect.minX, screen.maxX - 6 - w))
            rect.origin.y = max(screen.minY + 6, min(rect.minY, screen.maxY - 6 - h))
        }
        return rect
    }

    /// Where a shape's label goes (the pill's top centre): beside the shape
    /// when there is room on the display, else under it, else over it. Beside
    /// covers the least of the app: lists and forms run down, not across.
    static func labelAnchor(for item: DrawItem, bounds: CGRect?) -> CGPoint {
        let p = item.place
        let size = labelRect(item.spec.text ?? "", icon: item.spec.shape == .label ? item.spec.icon : nil, at: .zero).size
        switch item.spec.shape {
        case .label:
            guard item.onElement, let bounds else { return p.anchor }
            // Leave the next row of a form legible. A coordinate label must
            // stay at its supplied anchor, even if it overlaps another mark.
            if p.rect.minX - size.width - 16 >= bounds.minX {
                return CGPoint(x: p.rect.minX - size.width / 2 - 10, y: p.rect.midY - size.height / 2)
            }
            if p.rect.maxX + size.width + 16 < bounds.maxX {
                return CGPoint(x: p.rect.maxX + size.width / 2 + 10, y: p.rect.midY - size.height / 2)
            }
            return p.anchor.y + size.height < bounds.maxY - 6 ? p.anchor
                : CGPoint(x: p.rect.midX, y: p.rect.minY - size.height - 8)
        case .arrow, .line:
            let a = p.points.first ?? p.anchor, b = p.points.last ?? p.anchor
            // At the tail, away from the head.
            let up = a.y <= b.y
            return CGPoint(x: a.x, y: up ? a.y - size.height - 8 : a.y + 8)
        case .step:
            // Left of the badge (the margin, or outside the window), else right of it.
            let left = CGPoint(x: p.anchor.x - DrawMetrics.badge / 2 - 6 - size.width / 2, y: p.anchor.y - size.height / 2)
            if bounds.map({ left.x - size.width / 2 >= $0.minX + 8 }) ?? true { return left }
            return CGPoint(x: p.anchor.x + DrawMetrics.badge / 2 + 6 + size.width / 2, y: p.anchor.y - size.height / 2)
        default:
            let side = CGPoint(x: p.rect.maxX + 10 + size.width / 2, y: p.rect.midY - size.height / 2)
            if bounds.map({ side.x + size.width / 2 <= $0.maxX - 8 }) ?? true { return side }
            let below = CGPoint(x: p.rect.midX, y: p.rect.maxY + 8)
            if let b = bounds, below.y + size.height + 8 > b.maxY { return CGPoint(x: p.rect.midX, y: p.rect.minY - size.height - 8) }
            return below
        }
    }

    static func cardSize(_ text: String, icon: String?) -> CGSize {
        // Padding 14 + 14 and a little slack (SwiftUI wraps a few points
        // earlier than NSString measures); the icon sits in the header.
        let extra: CGFloat = 28 + 8
        let t = textSize(text, font: cardFont, width: cardWidth - extra)
        return CGSize(width: min(cardWidth + 20, max(134, t.width + extra)), height: t.height + 22 + cardHeader)
    }

    static func answerEstimate(_ text: String) -> CGSize {
        let t = textSize(text, font: NSFont.systemFont(ofSize: 14), width: answerWidth - 36)
        return CGSize(width: answerWidth, height: min(answerMaxHeight, t.height + 76 + 12 * CGFloat(text.filter { $0 == "\n" }.count)))
    }

    /// Where a card or the answer sits, in global points.
    static func cardRect(for item: DrawItem, bounds: CGRect, pointer: CGPoint) -> CGRect {
        let text = item.spec.text ?? ""
        if item.spec.shape == .answer {
            let size = answerEstimate(text)
            let target: CGRect? = item.spec.nums.isEmpty && item.spec.element == nil ? nil
                : (item.onElement ? item.place.rect : CGRect(origin: item.place.anchor, size: .zero))
            return OverlayGeometry.placeCard(size: size, near: target, pointer: pointer, in: bounds)
        }
        let size = cardSize(text, icon: item.spec.icon)
        let a = item.place.anchor
        return OverlayGeometry.placeCard(size: size, near: CGRect(origin: a, size: .zero).insetBy(dx: -1, dy: -1),
                                         pointer: pointer, in: bounds, margin: 8, topInset: 8)
    }

    /// The close button of a drawing: its top-right corner.
    static func closeRect(for item: DrawItem) -> CGRect {
        let p = item.place
        let corner: CGPoint
        switch item.spec.shape {
        case .arrow, .line: corner = p.points.first ?? p.anchor
        case .step, .label, .text: corner = CGPoint(x: p.anchor.x + 14, y: p.anchor.y - 14)
        default: corner = CGPoint(x: p.rect.maxX, y: p.rect.minY)
        }
        return CGRect(x: corner.x - close / 2, y: corner.y - close / 2, width: close, height: close)
    }
}

extension DrawItem {
    var color: Color {
        if let c = DrawColor.rgba(spec.color) { return Color(.sRGB, red: c.r, green: c.g, blue: c.b, opacity: c.a) }
        return Theme.Palette.brand
    }

    var lineWidth: CGFloat {
        if let w = spec.width { return CGFloat(w) }
        switch spec.shape {
        case .marker: return 16
        case .arrow: return 3.5
        case .stroke, .pen: return 3.5
        default: return 3
        }
    }

    /// The stroked path of a shape (global points), nil for badges, text and cards.
    var path: Path? {
        let p = place
        switch spec.shape {
        case .box, .highlight:
            return Path(roundedRect: p.rect, cornerRadius: min(11, min(p.rect.width, p.rect.height) / 3))
        case .circle, .ellipse:
            // Start at the top so the pen draws it the way a hand would.
            var path = Path()
            let c = CGPoint(x: p.rect.midX, y: p.rect.midY), rx = p.rect.width / 2, ry = p.rect.height / 2
            let n = 72
            for i in 0...n {
                let a = CGFloat(-Double.pi / 2 + 2 * Double.pi * Double(i) / Double(n))
                let q = CGPoint(x: c.x + rx * cos(a), y: c.y + ry * sin(a))
                if i == 0 { path.move(to: q) } else { path.addLine(to: q) }
            }
            path.closeSubpath()
            return path
        case .line:
            guard let a = p.points.first, let b = p.points.last else { return nil }
            var path = Path()
            path.move(to: a)
            path.addLine(to: b)
            return path
        case .arrow:
            guard let a = p.points.first, let b = p.points.last else { return nil }
            var path = Path()
            path.move(to: a)
            if let c = DrawGeometry.arrowControl(from: a, to: b, straight: spec.straight) {
                path.addQuadCurve(to: b, control: c)
            } else {
                path.addLine(to: b)
            }
            return path
        case .stroke, .pen, .marker:
            guard let first = p.points.first else { return nil }
            var path = Path()
            path.move(to: first)
            for s in Smooth.segments(p.points) { path.addCurve(to: s.end, control1: s.c1, control2: s.c2) }
            return path
        case .erase, .step, .label, .card, .text, .answer:
            return nil
        }
    }

    var isCard: Bool { spec.shape == .card || spec.shape == .answer }
}

/// Every drawing on one display, at one moment. Pure: the live overlay and
/// the screenshot tool render the same view.
struct DrawLayerContent: View {
    let items: [DrawItem]
    let time: Double
    /// The display, in global points.
    let bounds: CGRect
    var hover: String?
    var pointer: CGPoint = .zero
    var reduceMotion = Theme.Motion.reduce
    var onDismiss: (String) -> Void = { _ in }
    var onCardFrame: (String, CGRect) -> Void = { _, _ in }

    var body: some View {
        ZStack(alignment: .topLeading) {
            Color.clear
            Canvas { ctx, _ in
                ctx.translateBy(x: -bounds.minX, y: -bounds.minY)
                for item in items where !item.isCard {
                    DrawRenderer.draw(item, in: &ctx, time: time, bounds: bounds, hover: hover == item.id, reduce: reduceMotion)
                }
                for item in items where item.isCard && (item.spec.element != nil || !item.spec.nums.isEmpty) {
                    DrawRenderer.connector(item, card: DrawMetrics.cardRect(for: item, bounds: bounds, pointer: pointer),
                                           in: &ctx, time: time)
                }
            }
            .allowsHitTesting(false)
            ForEach(items.filter(\.isCard)) { item in
                let r = DrawMetrics.cardRect(for: item, bounds: bounds, pointer: pointer)
                let k = item.progress(at: time, reduceMotion: reduceMotion)
                Group {
                    if item.spec.shape == .answer {
                        AnswerCard(text: item.spec.text ?? "", icon: item.spec.icon, accent: item.color,
                                   onClose: { onDismiss(item.id) })
                    } else {
                        NoteCard(text: item.spec.text ?? "", icon: item.spec.icon, accent: item.color)
                            .frame(width: r.width, alignment: .leading)
                    }
                }
                .fixedSize(horizontal: false, vertical: true)
                .background(GeometryReader { g in
                    Color.clear.onAppear { onCardFrame(item.id, g.frame(in: .named("draw")).offsetBy(dx: bounds.minX, dy: bounds.minY)) }
                        .onChange(of: g.size) { _, _ in onCardFrame(item.id, g.frame(in: .named("draw")).offsetBy(dx: bounds.minX, dy: bounds.minY)) }
                })
                .opacity(item.opacity(at: time))
                .scaleEffect(reduceMotion ? 1 : 0.96 + 0.04 * k, anchor: .topLeading)
                .offset(x: r.minX - bounds.minX, y: r.minY - bounds.minY)
            }
        }
        .coordinateSpace(name: "draw")
        .frame(width: bounds.width, height: bounds.height, alignment: .topLeading)
    }
}

enum DrawRenderer {
    static func draw(_ item: DrawItem, in ctx: inout GraphicsContext, time: Double, bounds: CGRect, hover: Bool, reduce: Bool) {
        let alpha = item.opacity(at: time)
        guard alpha > 0.001 else { return }
        var c = ctx
        c.opacity = alpha
        let k = item.progress(at: time, reduceMotion: reduce)
        let color = item.color
        let w = item.lineWidth
        switch item.spec.shape {
        case .step:
            badge(item, in: &c, progress: k, reduce: reduce, bounds: bounds)
        case .label:
            pill(item.spec.text ?? "", icon: item.spec.icon, at: DrawMetrics.labelAnchor(for: item, bounds: bounds),
                 color: color, bounds: bounds, in: &c)
        case .text:
            text(item.spec.text ?? "", at: item.place.anchor, color: color, in: &c)
        default:
            guard let full = item.path else { break }
            let path = k < 1 ? full.trimmedPath(from: 0, to: k) : full
            if item.spec.shape == .marker {
                c.stroke(path, with: .color(color.opacity(0.38)), style: StrokeStyle(lineWidth: w, lineCap: .round, lineJoin: .round))
                break
            }
            // A two-tone silhouette remains legible above bright or dark windows.
            c.stroke(path, with: .color(Theme.Palette.midnight.opacity(0.29)),
                     style: StrokeStyle(lineWidth: w + 3.3, lineCap: .round, lineJoin: .round))
            c.stroke(path, with: .color(.white.opacity(0.91)),
                     style: StrokeStyle(lineWidth: w + 1.9, lineCap: .round, lineJoin: .round))
            c.stroke(path, with: .color(color), style: StrokeStyle(lineWidth: w, lineCap: .round, lineJoin: .round))
            if (item.spec.shape == .box || item.spec.shape == .highlight), k >= 1 {
                c.fill(full, with: .color(color.opacity(0.08)))
            }
            if item.spec.shape == .arrow, k > 0.8, let a = item.place.points.first, let b = item.place.points.last {
                var h = c
                h.opacity = alpha * min(1, (k - 0.8) / 0.2)
                head(from: a, to: b, straight: item.spec.straight, width: w, color: color, in: &h)
            }
            if let label = item.spec.text, !label.isEmpty, k > 0.6 {
                var l = c
                l.opacity = alpha * min(1, (k - 0.6) / 0.4)
                pill(label, icon: nil, at: DrawMetrics.labelAnchor(for: item, bounds: bounds), color: color, bounds: bounds, in: &l)
            }
        }
        if hover { closeButton(DrawMetrics.closeRect(for: item), in: &ctx) }
    }

    static func head(from a: CGPoint, to b: CGPoint, straight: Bool, width: CGFloat, color: Color, in c: inout GraphicsContext) {
        let control = DrawGeometry.arrowControl(from: a, to: b, straight: straight)
        let angle = DrawGeometry.headAngle(from: a, to: b, control: control)
        let size = 11 + Double(width) * 1.6
        let (l, r) = DrawGeometry.headCorners(tip: b, angle: angle, size: size)
        var tip = Path()
        tip.move(to: b)
        tip.addLine(to: l)
        tip.addLine(to: CGPoint(x: b.x - cos(angle) * size * 0.62, y: b.y - sin(angle) * size * 0.62))
        tip.addLine(to: r)
        tip.closeSubpath()
        c.stroke(tip, with: .color(.black.opacity(0.28)), style: StrokeStyle(lineWidth: 2.5, lineJoin: .round))
        c.fill(tip, with: .color(color))
    }

    static func pill(_ text: String, icon: String?, at anchor: CGPoint, color: Color, bounds: CGRect?, in c: inout GraphicsContext) {
        guard !text.isEmpty else { return }
        let r = DrawMetrics.labelRect(text, icon: icon, at: anchor, in: bounds)
        let shape = Path(roundedRect: r, cornerRadius: 9)
        c.drawLayer { layer in
            layer.addFilter(.shadow(color: Theme.Palette.shadow, radius: 6, y: 2))
            layer.fill(shape, with: .color(Theme.Palette.surface))
        }
        c.stroke(shape, with: .color(Theme.Palette.hairlineStrong), lineWidth: 1)
        var x = r.minX + 9
        mark(at: CGPoint(x: x + DrawMetrics.mark / 2, y: r.midY), disc: color, ink: .white, in: &c)
        x += DrawMetrics.markSpan
        if let icon {
            var image = c.resolve(Image(systemName: icon))
            image.shading = .color(Theme.Palette.ink2)
            c.draw(image, in: CGRect(x: x, y: r.midY - 7, width: 14, height: 14))
            x += 18
        }
        let title = c.resolve(Text(text).font(Font(DrawMetrics.labelFont)).foregroundColor(Theme.Palette.ink))
        c.draw(title, in: CGRect(x: x, y: r.minY + 5, width: r.maxX - x - 9, height: r.height - 8))
    }

    static func text(_ s: String, at p: CGPoint, color: Color, in c: inout GraphicsContext) {
        let size = DrawMetrics.textSize(s, font: DrawMetrics.textFont)
        let origin = CGPoint(x: p.x + DrawMetrics.markSpan, y: p.y)
        let rect = CGRect(x: p.x - 4, y: p.y - size.height / 2 - 3, width: size.width + DrawMetrics.markSpan + 8, height: size.height + 6)
        c.fill(Path(roundedRect: rect, cornerRadius: 7), with: .color(Theme.Palette.surface))
        mark(at: CGPoint(x: p.x + DrawMetrics.mark / 2, y: p.y), disc: color, ink: .white, in: &c)
        c.draw(c.resolve(Text(s).font(Font(DrawMetrics.textFont)).foregroundColor(Theme.Palette.ink)), at: origin, anchor: .leading)
    }

    /// Use a real path, including in offline ImageRenderer captures.
    static func mark(at p: CGPoint, disc: Color, ink: Color, in c: inout GraphicsContext) {
        let d = DrawMetrics.mark
        let frame = CGRect(x: p.x - d/2, y: p.y - d/2, width: d, height: d)
        c.fill(Path(roundedRect: frame, cornerRadius: 5), with: .color(Color(nsColor: NSColor(hex: 0x15161C))))
        c.fill(SeedMark.emblemPath(in: frame.insetBy(dx: 2.2, dy: 2.2)), with: .color(ink))
        c.stroke(Path(roundedRect: frame, cornerRadius: 5), with: .color(disc), lineWidth: 1.2)
    }

    static func badge(_ item: DrawItem, in c: inout GraphicsContext, progress k: Double, reduce: Bool, bounds: CGRect? = nil) {
        let p = item.place.anchor
        // A small pop: 0.6 -> 1.08 -> 1.
        let s = reduce ? 1 : (k < 0.7 ? 0.6 + 0.48 * k / 0.7 : 1.08 - 0.08 * (k - 0.7) / 0.3)
        let d = DrawMetrics.badge * s
        let r = CGRect(x: p.x - d / 2, y: p.y - d / 2, width: d, height: d)
        c.drawLayer { l in
            l.addFilter(.shadow(color: .black.opacity(0.3), radius: 4, y: 2))
            l.fill(Path(roundedRect: r, cornerRadius: 8 * s), with: .color(Theme.Palette.brand))
        }
        c.stroke(Path(roundedRect: r, cornerRadius: 8 * s), with: .color(.white), lineWidth: 2.5)
        c.stroke(Path(roundedRect: r.insetBy(dx: -1.7, dy: -1.7), cornerRadius: 9 * s), with: .color(item.color), lineWidth: 1)
        let n = c.resolve(Text("\(item.spec.step ?? 1)").font(.system(size: 13 * s, weight: .bold, design: .rounded)).foregroundColor(.white))
        c.draw(n, at: p)
        if let label = item.spec.text, !label.isEmpty, k > 0.5 {
            var a = DrawMetrics.labelAnchor(for: item, bounds: bounds)
            if item.spec.icon != nil { a.x += 9 }
            pill(label, icon: item.spec.icon, at: a, color: item.color, bounds: bounds, in: &c)
        }
    }

    static func closeButton(_ r: CGRect, in c: inout GraphicsContext) {
        c.drawLayer { l in
            l.addFilter(.shadow(color: .black.opacity(0.3), radius: 3, y: 1))
            l.fill(Path(roundedRect: r, cornerRadius: 6), with: .color(Theme.Palette.surface))
        }
        c.stroke(Path(roundedRect: r, cornerRadius: 6), with: .color(Theme.Palette.hairlineStrong), lineWidth: 1)
        var x = Path()
        let i = r.insetBy(dx: 5.5, dy: 5.5)
        x.move(to: CGPoint(x: i.minX, y: i.minY))
        x.addLine(to: CGPoint(x: i.maxX, y: i.maxY))
        x.move(to: CGPoint(x: i.maxX, y: i.minY))
        x.addLine(to: CGPoint(x: i.minX, y: i.maxY))
        c.stroke(x, with: .color(Theme.Palette.ink), style: StrokeStyle(lineWidth: 1.6, lineCap: .round))
    }

    /// A thin dashed line from a card to what it is about.
    static func connector(_ item: DrawItem, card: CGRect, in c: inout GraphicsContext, time: Double) {
        let target = item.onElement ? item.place.rect : CGRect(origin: item.place.anchor, size: .zero)
        let from = DrawGeometry.edgePoint(of: card, from: CGPoint(x: target.midX, y: target.midY),
                                          center: CGPoint(x: card.midX, y: card.midY))
        let to = DrawGeometry.edgePoint(of: target.insetBy(dx: -4, dy: -4), from: from,
                                        center: CGPoint(x: target.midX, y: target.midY))
        guard hypot(to.x - from.x, to.y - from.y) > 12 else { return }
        var path = Path()
        path.move(to: from)
        let hinge = (from.x + to.x) / 2
        path.addCurve(to: to, control1: CGPoint(x: hinge, y: from.y), control2: CGPoint(x: hinge, y: to.y))
        var l = c
        l.opacity = item.opacity(at: time) * 0.8
        l.stroke(path, with: .color(item.color), style: StrokeStyle(lineWidth: 1.8, lineCap: .round, dash: [1, 5]))
        l.fill(Path(ellipseIn: CGRect(x: to.x - 3, y: to.y - 3, width: 6, height: 6)), with: .color(item.color))
    }
}

/// An action in the answer header, also available to VoiceOver.
struct CardButton: View {
    let title: String?
    let symbol: String
    let help: String
    let action: () -> Void
    @ViewState private var hover = false

    var body: some View {
        HStack(spacing: 4) {
            Image(systemName: symbol).font(.system(size: 10, weight: .bold))
            if let title { Text(title).font(Theme.Typography.caption) }
        }
        .foregroundStyle(hover ? Theme.Palette.accent : Theme.Palette.ink2)
        .padding(.horizontal, title == nil ? 8 : 10)
        .frame(height: 27)
        .background(hover ? Theme.Palette.tint : Theme.Palette.quiet, in: RoundedRectangle(cornerRadius: 8))
        .contentShape(Rectangle())
        .onHover { hover = $0 }
        .onTapGesture(perform: action)
        .help(help)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(help)
        .accessibilityAddTraits(.isButton)
        .accessibilityAction(.default, action)
    }
}

/// Always identify who drew a note, even on a white app window.
struct NoteCard: View {
    let text: String
    let icon: String?
    let accent: Color
    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 7) {
                SeedWordmark(size: 13)
                if let icon {
                    Spacer(minLength: 3)
                    Image(systemName: icon).foregroundStyle(accent).font(Theme.Typography.label)
                }
            }.frame(height: DrawMetrics.cardHeader - 6)
            Text(text).font(Font(DrawMetrics.cardFont)).foregroundStyle(Theme.Palette.ink)
                .fixedSize(horizontal: false, vertical: true)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(tr("SeedDive 备注，\(text)", "SeedDive note, \(text)"))
        .padding(.horizontal, 14).padding(.vertical, 11)
        .frame(maxWidth: .infinity, alignment: .leading)
        .layeredPanel(RoundedRectangle(cornerRadius: 13, style: .continuous))
    }
}

/// The written answer: headings, steps, lists and code; scrolls when long;
/// Copy and close at the top. A click on the card dismisses it.
private struct OfflineDrawing: EnvironmentKey {
    static let defaultValue = false
}

extension EnvironmentValues {
    var offlineDrawing: Bool {
        get { self[OfflineDrawing.self] }
        set { self[OfflineDrawing.self] = newValue }
    }
}

struct AnswerCard: View {
    @Environment(\.offlineDrawing) private var offline
    let text: String
    let icon: String?
    let accent: Color
    var onClose: () -> Void = {}
    @ViewState private var copied = false

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 6) {
                SeedWordmark(size: 15)
                if let icon { Image(systemName: icon).foregroundStyle(accent).font(Theme.Typography.label) }
                Spacer()
                // Plain SwiftUI taps (no AppKit buttons): the same in the panel and in offscreen renders.
                CardButton(title: copied ? tr("已复制", "Copied") : tr("复制", "Copy"), symbol: copied ? "checkmark" : "doc.on.doc", help: tr("复制回答", "Copy the answer")) {
                    NSPasteboard.general.clearContents()
                    NSPasteboard.general.setString(AnswerBlock.plain(text), forType: .string)
                    copied = true
                }
                CardButton(title: nil, symbol: "xmark", help: tr("关闭回答（Esc）", "Dismiss the answer (Esc)"), action: onClose)
            }
            .padding(.horizontal, 14)
            .padding(.vertical, 10)
            Rectangle().fill(Theme.Palette.hairline).frame(height: 1).padding(.horizontal, 14)
            ViewThatFits(in: .vertical) {
                blocks
                if offline {
                    // ImageRenderer omits AppKit scrollers. Show the same first
                    // viewport, including a bottom fade for the unseen content.
                    blocks.fixedSize(horizontal: false, vertical: true)
                        .frame(height: DrawMetrics.answerMaxHeight - 48, alignment: .top).clipped()
                        .overlay(alignment: .bottom) {
                            LinearGradient(colors: [Theme.Palette.surface.opacity(0), Theme.Palette.surface],
                                           startPoint: .top, endPoint: .bottom).frame(height: 34)
                        }
                } else { ScrollView(.vertical) { blocks } }
            }
            .frame(maxHeight: DrawMetrics.answerMaxHeight - 48)
        }
        .frame(width: DrawMetrics.answerWidth, alignment: .leading)
        .clipShape(RoundedRectangle(cornerRadius: Theme.Radius.bubble, style: .continuous))
        .layeredPanel(RoundedRectangle(cornerRadius: Theme.Radius.bubble, style: .continuous))
        .contentShape(Rectangle())
        .onTapGesture(perform: onClose)
        // Belt and braces with attributed(): no URL ever opens from the card.
        .environment(\.openURL, OpenURLAction { _ in .discarded })
        .accessibilityElement(children: .contain)
        .accessibilityLabel(tr("SeedDive 的回答", "SeedDive’s answer"))
    }

    var blocks: some View {
        VStack(alignment: .leading, spacing: 8) {
            ForEach(Array(AnswerBlock.parse(text).enumerated()), id: \.offset) { _, b in block(b) }
        }
        .lineSpacing(3)
        .padding(.horizontal, 18)
        .padding(.vertical, 15)
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    func inline(_ s: String) -> Text { Text(Self.attributed(s)) }

    /// Bold, italic and code from inline markdown, never a live link: a
    /// `[text](url)` or `<url>` becomes plain text, so nothing on the card
    /// opens a page in one click past the gate (the model wrote it).
    static func attributed(_ s: String) -> AttributedString {
        var md = (try? AttributedString(markdown: s, options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace)))
            ?? AttributedString(s)
        let linked = md.runs.filter { $0.link != nil }.map(\.range)
        for r in linked { md[r].link = nil }
        return md
    }

    @ViewBuilder func block(_ b: AnswerBlock) -> some View {
        switch b {
        case .heading(let level, let t):
            inline(t).font(.system(size: level == 1 ? 18 : 15, weight: .semibold)).foregroundStyle(Theme.Palette.ink)
                .padding(.top, 2)
        case .paragraph(let t):
            inline(t).font(.system(size: 14)).foregroundStyle(Theme.Palette.ink).fixedSize(horizontal: false, vertical: true)
        case .bullet(let t):
            HStack(alignment: .firstTextBaseline, spacing: 7) {
                RoundedRectangle(cornerRadius: 2).fill(Theme.Palette.accent).frame(width: 6, height: 6).alignmentGuide(.firstTextBaseline) { $0[.bottom] - 1 }
                inline(t).font(.system(size: 14)).foregroundStyle(Theme.Palette.ink).fixedSize(horizontal: false, vertical: true)
            }
        case .numbered(let n, let t):
            HStack(alignment: .firstTextBaseline, spacing: 7) {
                Text("\(n)").font(.system(size: 11, weight: .semibold)).foregroundStyle(Theme.Palette.accent)
                    .frame(width: 20, height: 20).background(Theme.Palette.tint, in: RoundedRectangle(cornerRadius: 6))
                inline(t).font(.system(size: 14)).foregroundStyle(Theme.Palette.ink).fixedSize(horizontal: false, vertical: true)
            }
        case .code(let t):
            Text(t).font(Theme.Typography.mono).foregroundStyle(Theme.Palette.ink)
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(12)
                .background(RoundedRectangle(cornerRadius: 10).fill(Theme.Palette.surfaceSunken))
        case .rule:
            Rectangle().fill(Theme.Palette.hairline).frame(height: 1)
        }
    }
}
