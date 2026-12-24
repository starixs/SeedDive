import FreefallClient
import SwiftUI

/// All strokes are opaque surface/ink mixtures. Only complete layers fade.
struct RoseInk {
    let tones: [Color]
    init(background: Color, ink: Color, environment: EnvironmentValues) {
        let a = background.resolve(in: environment), b = ink.resolve(in: environment)
        tones = (0...64).map { i in
            let k = Double(i) / 64
            func mix(_ x: Float, _ y: Float) -> Double { Double(x) + Double(y - x) * k }
            return Color(.sRGB, red: mix(a.red, b.red), green: mix(a.green, b.green), blue: mix(a.blue, b.blue))
        }
    }
    subscript(_ tone: Double) -> GraphicsContext.Shading {
        .color(tones[min(64, max(0, Int((tone * 64).rounded())))])
    }
}

extension RoseFrame {
    func draw(in context: inout GraphicsContext, size: CGSize, palette: RoseInk, motion: IslandMotion) {
        context.scaleBy(x: size.width / 64, y: size.height / 64)
        if seedOpacity > 0 {
            var base = context
            base.opacity = seedOpacity
            base.fill(SeedMark.emblemPath(in: CGRect(x: 6, y: 6, width: 52, height: 52)), with: palette[1])
        }
        if ink > 0 {
            var curve = context
            curve.translateBy(x: 32, y: 32)
            curve.rotate(by: .radians(angle))
            curve.translateBy(x: -32, y: -32)
            if ink < 1 {
                curve.opacity = ink
                curve.drawLayer { drawLap(in: &$0, palette: palette, motion: motion) }
            } else {
                drawLap(in: &curve, palette: palette, motion: motion)
            }
        }
        guard let mark, markOpacity > 0, written > 0 else { return }
        var glyph = context
        glyph.translateBy(x: shake, y: 0)
        glyph.opacity = markOpacity
        var path = Path()
        if mark == .done {
            path.addLines([CGPoint(x: 17, y: 33), CGPoint(x: 27, y: 43), CGPoint(x: 47, y: 22)])
        } else {
            path.addLines([CGPoint(x: 21, y: 21), CGPoint(x: 43, y: 43)])
            path.move(to: CGPoint(x: 43, y: 21))
            path.addLine(to: CGPoint(x: 21, y: 43))
        }
        glyph.stroke(path.trimmedPath(from: 0, to: written), with: palette[1],
                     style: StrokeStyle(lineWidth: motion.markWidth, lineCap: .round, lineJoin: .round))
    }

    private func drawLap(in ctx: inout GraphicsContext, palette: RoseInk, motion: IslandMotion) {
        let floorTone = guide * motion.guideTone
        var path = Path()
        path.addLines(points)
        path.closeSubpath()
        ctx.stroke(path, with: palette[floorTone], style: StrokeStyle(lineWidth: motion.guideWidth, lineJoin: .round))
        let count = motion.particleCount
        for i in 0..<count {
            let id = Double(i)
            var p = position(id / Double(count))
            let phi = id * 2.399963 + head * .pi * 2
            let lift = scatter + pulse * 1.65
            p.x += lift * cos(phi)
            p.y += lift * sin(phi)
            let distance = hypot(p.x - 32, p.y - 32)
            if distance > 28 { p = RosePath.blend(RosePath.center, p, 28 / distance) }
            let radius = 1.22 + 0.42 * cos(2 * phi) + pulse * 0.24 + scatter * 0.14
            let dot = CGRect(x: p.x - radius, y: p.y - radius, width: radius * 2, height: radius * 2)
            ctx.fill(Path(ellipseIn: dot), with: palette[floorTone + guide * (0.22 + 0.13 * cos(phi) + scatter * 0.09)])
        }
        let segments = max(1, Int(ceil(trail * Double(points.count))))
        var previous = position(head - trail)
        for i in 1...segments {
            let t = Double(i) / Double(segments)
            let next = position(head - trail * (1 - t))
            let width = motion.guideWidth + (motion.headWidth - motion.guideWidth) * pow(t, motion.widthPower)
            var stroke = Path()
            stroke.move(to: previous)
            stroke.addLine(to: next)
            ctx.stroke(stroke, with: palette[floorTone + (1 - floorTone) * pow(t, motion.fadePower)],
                       style: StrokeStyle(lineWidth: width, lineCap: .round))
            previous = next
        }
    }
}

private struct RoseCanvas: View {
    let signal: IslandSignal
    let level: Int?
    let size: CGFloat
    let background: Color
    let ink: Color
    let motion: IslandMotion
    var still = false
    @Environment(\.self) private var environment
    @Environment(\.accessibilityReduceMotion) private var reduced
    @ViewState private var clock = RoseClock()
    @ViewState private var settled = false

    var body: some View {
        let quiet = still || reduced || Theme.Motion.reduce
        let palette = RoseInk(background: background, ink: ink, environment: environment)
        let settles = signal.terminal || signal == .idle
        TimelineView(.animation(minimumInterval: 1 / 60, paused: quiet || (settled && settles))) { tick in
            let time = tick.date.timeIntervalSinceReferenceDate
            Canvas { context, bounds in
                let sample = clock.frame(signal: signal, at: time, level: level, motion: motion, still: quiet)
                sample.draw(in: &context, size: bounds, palette: palette, motion: motion)
            }
        }
        .frame(width: size, height: size)
        .task(id: signal) {
            settled = false
            guard !quiet else { return }
            if signal == .idle {
                let hold = max(0.05, motion.morph + 0.08)
                try? await Task.sleep(for: .seconds(hold))
                if !Task.isCancelled { settled = true }
                return
            }
            guard signal.terminal else { return }
            let hold = max(motion.fadeOut, 0.14 + motion.write + (signal == .error ? 0.62 : 0.06))
            try? await Task.sleep(for: .seconds(hold))
            if !Task.isCancelled { settled = true }
        }
        .accessibilityHidden(true)
    }
}

struct IslandMark: View {
    let signal: IslandSignal
    var level: Int? = nil
    var size: CGFloat = 28
    var background: Color = Theme.Palette.surface
    var ink: Color = Theme.Palette.ink
    var still = false
    #if DEBUG
    @ObservedObject private var tuner = IslandTuner.shared
    private var motion: IslandMotion { tuner.motion }
    #else
    private let motion = IslandMotion()
    #endif

    var body: some View {
        if still && signal == .idle {
            SeedMark(size: size - 2)
        } else {
            RoseCanvas(signal: signal, level: level, size: size, background: background, ink: ink,
                       motion: motion, still: still)
        }
    }
}

#if DEBUG
struct IslandMotionPreview: View {
    let signal: IslandSignal
    let size: CGFloat
    let motion: IslandMotion
    let replay: Int
    var body: some View {
        RoseCanvas(signal: signal, level: nil, size: size, background: Theme.Palette.surface,
                   ink: Theme.Palette.ink, motion: motion).id(replay)
    }
}
#endif
