import AppKit
import FreefallCore
import ImageIO
import SwiftUI
import UniformTypeIdentifiers

/// Offscreen pictures of the drawing layer, for tests and the screenshot
/// tool (`stardive-client draw-shots`). Nothing on screen is read: the background is a
/// picture of FixtureApp that FixtureApp rendered itself.
/// A plain macOS window frame around FixtureApp's offscreen picture.
struct FixtureWindow: View {
    let image: CGImage?
    let scale: CGFloat
    let dark: Bool
    var body: some View {
        VStack(spacing: 0) {
            ZStack {
                HStack(spacing: 8) {
                    ForEach([Color(red: 1, green: 0.37, blue: 0.34), Color(red: 1, green: 0.74, blue: 0.18),
                             Color(red: 0.16, green: 0.79, blue: 0.25)], id: \.self) { c in
                        Circle().fill(c).frame(width: 12, height: 12)
                    }
                    Spacer()
                }
                .padding(.leading, 12)
                Text("StarDive  ·  FixtureApp").font(Theme.Typography.label).foregroundStyle(Theme.Palette.ink)
            }
            .frame(width: 420, height: 28)
            .background(Theme.Palette.surfaceSunken)
            if let image {
                Image(decorative: image, scale: scale).resizable().frame(width: 420, height: 340)
            } else {
                Rectangle().fill(Theme.Palette.surface).frame(width: 420, height: 340)
            }
        }
        .clipShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
        .overlay(RoundedRectangle(cornerRadius: 10, style: .continuous).stroke(Color.black.opacity(0.18), lineWidth: 0.5))
        .shadow(color: Theme.Palette.shadow, radius: 24, y: 13)
    }
}

public enum DrawShots {
    @MainActor
    public static func render<V: View>(_ view: V, size: CGSize, scale: CGFloat = 2) -> CGImage? {
        let r = ImageRenderer(content: view.frame(width: size.width, height: size.height).environment(\.offlineDrawing, true))
        r.scale = scale
        r.isOpaque = false
        return r.cgImage
    }

    /// Render the actual scrollable card in an NSHostingView for comparison
    /// with the portable first-viewport rendering above.
    @MainActor public static func answer(_ text: String) -> some View {
        AnswerCard(text: text, icon: nil, accent: Theme.Palette.accent).padding(24)
            .background(Theme.Palette.tint)
    }

    @MainActor public static func decision(_ point: CGPoint, hidden: Bool) -> some View {
        let model = BuddyModel(initialPointer: point)
        model.visible = !hidden
        let now = BuddyModel.now
        model.confirm = .init(id: "sample", summary: tr("将评审纪要发送给林小满？", "Send the review notes to Lin?"),
                              total: 5, start: now - 1.1)
        model.state = .waiting
        model.advance(pointer: point, now: now)
        let screen = CGRect(x: 0, y: 0, width: 640, height: 260)
        return OverlayRootView(model: model, origin: .zero, size: screen.size, displays: [screen])
            .background(Theme.Gradient.backdrop)
    }

    public static func writePNG(_ image: CGImage, to url: URL) throws {
        guard let dest = CGImageDestinationCreateWithURL(url as CFURL, UTType.png.identifier as CFString, 1, nil) else {
            throw CocoaError(.fileWriteUnknown)
        }
        CGImageDestinationAddImage(dest, image, nil)
        guard CGImageDestinationFinalize(dest) else { throw CocoaError(.fileWriteUnknown) }
    }

    public static func loadPNG(_ url: URL) -> CGImage? {
        guard let src = CGImageSourceCreateWithURL(url as CFURL, nil) else { return nil }
        return CGImageSourceCreateImageAtIndex(src, 0, nil)
    }

    /// One screenshot: a desktop, the FixtureApp window (its own offscreen
    /// render) at `windowOrigin`, the drawings at `time`, and optionally the
    /// companion gliding (`flight`: from, to, progress) or resting at a point.
    public struct Scene {
        public var items: [DrawItem]
        public var time: Double
        public var hover: String?
        public var flight: (from: CGPoint, to: CGPoint, progress: Double)?
        public var companion: CGPoint?
        public var dark = false
        public init(items: [DrawItem], time: Double = 3, hover: String? = nil, flight: (from: CGPoint, to: CGPoint, progress: Double)? = nil,
                    companion: CGPoint? = nil, dark: Bool = false) {
            self.items = items
            self.time = time
            self.hover = hover
            self.flight = flight
            self.companion = companion
            self.dark = dark
        }
    }

    @MainActor
    public static func scene(_ s: Scene, fixture: CGImage?, size: CGSize, windowOrigin: CGPoint, scale: CGFloat = 2) -> CGImage? {
        let bounds = CGRect(origin: .zero, size: size)
        var tip: CGPoint?
        var trail: [(CGPoint, CGFloat, Double)] = []
        if let f = s.flight {
            let fl = Flight.plan(from: f.from, to: f.to, at: 0)
            let t = f.progress * fl.duration
            tip = fl.pose(at: t).point
            trail = fl.trail(at: t)
        } else if let c = s.companion {
            tip = c
        }
        let view = ZStack(alignment: .topLeading) {
            LinearGradient(colors: s.dark ? [Theme.Palette.midnight, Theme.Palette.tint] : [Theme.Palette.tint, Theme.Palette.surfaceSunken],
                           startPoint: .topLeading, endPoint: .bottomTrailing)
            SeedOrbit().stroke(Theme.Palette.accent.opacity(0.07), lineWidth: 2)
                .frame(width: 760, height: 760).rotationEffect(.degrees(-24)).offset(x: -135, y: -45).frame(width: size.width, height: size.height, alignment: .topLeading).clipped()
            FixtureWindow(image: fixture, scale: scale, dark: s.dark)
                .offset(x: windowOrigin.x, y: windowOrigin.y)
            DrawLayerContent(items: s.items, time: s.time, bounds: bounds, hover: s.hover,
                             pointer: CGPoint(x: size.width - 40, y: 40), reduceMotion: false)
            if let tip {
                Canvas { ctx, _ in
                    for (p, d, a) in trail {
                        ctx.fill(Path(ellipseIn: CGRect(x: p.x - d / 2, y: p.y - d / 2, width: d, height: d)),
                                 with: .color(Theme.Palette.brand.opacity(a)))
                    }
                }
                GuidePointer(state: .working, time: s.time)
                    .position(x: tip.x - 3 + 14, y: tip.y - 3 + 14)
            }
        }
        .environment(\.colorScheme, s.dark ? .dark : .light)
        return render(view.frame(width: bounds.width, height: bounds.height), size: size, scale: scale)
    }

    /// Drawings at `time` over `background` (points = background pixels / scale).
    @MainActor
    public static func composite(_ items: [DrawItem], over background: CGImage?, size: CGSize, time: Double, scale: CGFloat = 2,
                                 hover: String? = nil, dark: Bool = false, reduceMotion: Bool = false) -> CGImage? {
        let bounds = CGRect(origin: .zero, size: size)
        let view = ZStack(alignment: .topLeading) {
            if let background {
                Image(decorative: background, scale: scale).resizable().frame(width: size.width, height: size.height)
            } else {
                Rectangle().fill(dark ? Color(white: 0.12) : Color(white: 0.96))
            }
            DrawLayerContent(items: items, time: time, bounds: bounds, hover: hover, pointer: CGPoint(x: size.width - 40, y: 40),
                             reduceMotion: reduceMotion)
        }
        .environment(\.colorScheme, dark ? .dark : .light)
        return render(view, size: size, scale: scale)
    }
}
