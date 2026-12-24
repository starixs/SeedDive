import SwiftUI
import FreefallClient

extension IslandSignal {
    var terminal: Bool { self == .done || self == .error }
}

extension IslandMotion {
    func phase(_ signal: IslandSignal) -> Phase {
        switch signal {
        case .working: return working
        case .thinking: return thinking
        case .listening: return Phase(speed: 38, spin: 0, trail: 0.32, guide: 1, petals: 1)
        default: return waiting
        }
    }
}

/// A closed lap, with no repeated endpoint. The two ends of a morph share
/// the same arc-length index even when interrupted by another state.
struct RosePath {
    static let count = 240
    static let center = CGPoint(x: 32, y: 32)
    let points: [CGPoint]
    let length: Double

    init(precomputed points: [CGPoint]) {
        self.points = points
        var total = 0.0
        for i in points.indices {
            let a = points[i], b = points[(i + 1) % points.count]
            total += hypot(b.x - a.x, b.y - a.y)
        }
        self.length = max(1e-9, total)
    }

    init(samples: [CGPoint], count: Int = Self.count) {
        var distances = [0.0]
        for i in samples.indices {
            let a = samples[i], b = samples[(i + 1) % samples.count]
            distances.append(distances[i] + hypot(b.x - a.x, b.y - a.y))
        }
        let total = distances[samples.count]
        var index = 0
        let lap = (0..<count).map { i -> CGPoint in
            let target = Double(i) / Double(count) * total
            while distances[index + 1] <= target && index + 1 < samples.count { index += 1 }
            let t = (target - distances[index]) / max(1e-9, distances[index + 1] - distances[index])
            return Self.blend(samples[index], samples[(index + 1) % samples.count], t)
        }
        points = lap
        length = total
    }

    static func blend(_ a: CGPoint, _ b: CGPoint, _ t: Double) -> CGPoint {
        CGPoint(x: a.x + (b.x - a.x) * t, y: a.y + (b.y - a.y) * t)
    }

    static func curve(_ signal: IslandSignal, motion: IslandMotion) -> RosePath {
        let k = motion.phase(signal).petals
        let rose = signal != .listening && signal != .waking && motion.family == .rose
        // Odd roses close at π. A second lap would retrace every petal.
        let span = rose && !k.isMultiple(of: 2) ? Double.pi : 2 * Double.pi
        return RosePath(samples: (0..<1440).map { i in
            let t = span * Double(i) / 1440
            let radius: Double
            if signal == .listening || signal == .waking {
                radius = 19.5 + 2.2 * cos(2 * t - 0.65)
            } else if rose {
                radius = 26 * cos(Double(k) * t)
            } else if motion.family == .circle {
                radius = 23
            } else {
                let waves: Double = signal == .working ? 9 : signal == .thinking ? 6 : 3
                radius = 22 + (signal == .waiting ? 3 : 4) * sin(waves * t)
            }
            return CGPoint(x: 32 + radius * sin(t), y: 32 - radius * cos(t))
        })
    }

    /// Flatten the original cubic and quadratic paths once, before resampling.
    static let seed: [CGPoint] = {
        let shape = SeedMark.emblemPath(in: CGRect(x: 6, y: 6, width: 52, height: 52))
        var samples = [CGPoint]()
        var parts = [[CGPoint]]()
        shape.forEach { element in
            let a = samples.last ?? center
            switch element {
            case .move(let p), .line(let p): samples.append(p)
            case let .quadCurve(p, c):
                for i in 1...24 {
                    let t = Double(i) / 24
                    samples.append(blend(blend(a, c, t), blend(c, p, t), t))
                }
            case let .curve(p, c, d):
                for i in 1...24 {
                    let t = Double(i) / 24
                    let mid = blend(c, d, t)
                    samples.append(blend(blend(blend(a, c, t), mid, t), blend(mid, blend(d, p, t), t), t))
                }
            case .closeSubpath:
                if !samples.isEmpty { parts.append(samples); samples.removeAll(keepingCapacity: true) }
            }
        }
        if !samples.isEmpty { parts.append(samples) }
        let contours = parts.filter { $0.count > 1 }
        guard !contours.isEmpty else { return Array(repeating: center, count: count) }
        return contours.enumerated().flatMap { index, samples in
            let n = (index + 1) * count / contours.count - index * count / contours.count
            return RosePath(samples: samples, count: n).points
        }
    }()
    static let seedPath = RosePath(precomputed: seed)
}

/// One clock per visible island, kept outside the phase-specific content.
final class RoseClock {
    private var last: Double?
    private var changed = 0.0
    private var appeared = 0.0
    private var source = RosePath.seed
    private var target: RosePath?
    private var motion = IslandMotion()
    private var signal = IslandSignal.idle
    private var speed = 0.0, spin = 0.0, angle = 0.0, elapsed = 0.0
    private var guide = 0.0, trail = 0.0, amplitude = 0.0
    private var leaving: IslandSignal?
    private var oldProgress = 0.0
    private var oldOpacity = 0.0
    private var startInk = 0.0
    private var current = RoseFrame()

    func frame(signal next: IslandSignal, at time: Double, level: Int?, motion config: IslandMotion,
               still: Bool = false) -> RoseFrame {
        let dt = min(1.0 / 15, max(0, time - (last ?? time)))
        let first = last == nil
        last = time
        if first { appeared = time }
        if next == .idle {
            if first || still {
                signal = .idle
                motion = config
                source = RosePath.seed
                target = RosePath.seedPath
                angle = 0
                speed = 0
                spin = 0
                guide = 0
                trail = 0
                amplitude = 0
                current.points = RosePath.seed
                current.seedOpacity = 1
                current.ink = 0
                current.guide = 0
                current.trail = 0
                current.angle = 0
                current.mark = nil
                current.markOpacity = 0
                current.scatter = 0
                current.pulse = 0
                current.shake = 0
                return current
            }
            if signal != .idle {
                changed = time
                startInk = current.ink
                leaving = current.mark
                oldProgress = current.written
                oldOpacity = current.markOpacity
                source = current.points
                target = RosePath.seedPath
                angle = angle.remainder(dividingBy: 2 * .pi)
                signal = .idle
                motion = config
            }
            let age = max(0, time - changed)
            let progress = min(1, age / max(0.01, config.morph))
            // True time-reversal of idle -> active (`u` goes 1 -> 0): keep the
            // listening ring circular while bursting into 5pt particles, then
            // pull into SeedMark only as the ring ink fades out.
            let u = max(0, 1 - progress)
            let t = pow(progress, 3)
            let fadeWindow = max(0.01, min(0.24, config.morph * 0.5))
            current.ink = startInk * min(1, (u * config.morph) / fadeWindow)
            current.seedOpacity = max(0, 1 - u * 2.6)
            current.mark = leaving
            current.written = oldProgress
            current.markOpacity = oldOpacity * max(0, 1 - age / 0.16)
            current.guide = guide
            current.trail = trail * u
            current.scatter = progress >= 1 ? 0 : sin(.pi * u) * 5
            current.pulse = 0
            current.shake = 0
            if progress >= 1 {
                angle = 0
                speed = 0
                spin = 0
                trail = 0
                amplitude = 0
                current.points = RosePath.seed
                current.angle = 0
            } else {
                let lap = max(1e-9, target?.length ?? RosePath.seedPath.length)
                current.head = (current.head + speed * u * dt / lap).truncatingRemainder(dividingBy: 1)
                for i in RosePath.seed.indices {
                    current.points[i] = RosePath.blend(source[i], RosePath.seed[i], t)
                }
                current.angle = angle * u
            }
            return current
        }
        if first || signal != next || motion != config {
            let fromIdle = !first && signal == .idle
            if fromIdle {
                appeared = time
                source = current.points
                startInk = current.ink
            } else {
                startInk = current.ink
                if !next.terminal { source = current.points }
            }
            changed = time
            leaving = current.mark
            oldProgress = current.written
            oldOpacity = current.markOpacity
            if !next.terminal {
                target = RosePath.curve(next, motion: config)
            }
            signal = next
            motion = config
        }
        // The panel is still opening for the first part of the reveal.
        // Give the two wings time to register before they separate.
        let reveal = appeared + 0.11
        let age = still ? 10 : max(0, time - (next.terminal ? changed : max(changed, reveal)))
        let entrance = still ? 1 : min(1, max(0, time - reveal) / config.morph)
        current.seedOpacity = next.terminal ? 0 : max(0, 1 - entrance * 2.6)
        let phase = config.phase(next)
        let gain = still || first ? 1 : min(1, dt * (next == .error ? 16 : next == .done ? 4 : 7))
        speed += ((next.terminal ? 0 : phase.speed) - speed) * gain
        spin += ((next.terminal ? 0 : phase.spin) - spin) * gain
        guide += (phase.guide - guide) * gain
        trail += (phase.trail - trail) * gain
        let volume = next == .listening ? Double(min(5, max(0, level ?? 0))) / 5 : 0
        amplitude += (volume - amplitude) * min(1, dt * 15)
        current.shake = 0
        if next.terminal {
            current.ink = startInk * max(0, 1 - age / config.fadeOut)
            current.mark = next
            current.markOpacity = 1
            let written = (age - 0.14) / config.write
            current.written = min(1, max(0, written))
            let t = age - 0.14 - config.write
            if next == .error && !still && t >= 0 && t < 0.58 {
                current.shake = config.shake * sin(14 * .pi * t) * exp(-7 * t)
            }
            return current
        }
        guard let target else { return current }
        let t = 1 - pow(1 - min(1, age / config.morph), 3)
        current.ink = startInk + (1 - startInk) * min(1, age / 0.24)
        current.mark = leaving
        current.written = oldProgress
        current.markOpacity = oldOpacity * max(0, 1 - age / 0.16)
        current.guide = guide
        current.trail = trail
        current.scatter = entrance >= 1 ? 0 : sin(.pi * entrance) * 5
        if still {
            angle = 0
            elapsed = 0
            current.head = 0.12
        } else {
            angle += spin * dt
            elapsed += dt
            current.head = (current.head + speed * dt / target.length).truncatingRemainder(dividingBy: 1)
        }
        current.pulse = still ? 0 : amplitude
        for i in target.points.indices {
            var p = target.points[i]
            if next == .listening && !still {
                let theta = Double(i) * 2 * .pi / Double(RosePath.count)
                let wave = sin(theta * 5 - elapsed * 5) * 2.1
                let r = min(26 / 21.7, 1 + 0.035 * sin(elapsed * 2.7) + amplitude * (1.9 + wave) / 22)
                p = RosePath.blend(RosePath.center, p, r)
            }
            current.points[i] = RosePath.blend(source[i], p, t)
        }
        current.angle = angle
        return current
    }
}

struct RoseFrame {
    var points = RosePath.seed
    var head = 0.0, angle = 0.0, ink = 0.0, guide = 1.0, trail = 0.0
    var pulse = 0.0, scatter = 0.0, seedOpacity = 0.0
    var mark: IslandSignal?
    var written = 0.0, markOpacity = 0.0, shake = 0.0

    func position(_ fraction: Double) -> CGPoint {
        let index = (fraction - floor(fraction)) * Double(points.count)
        let i = Int(index)
        return RosePath.blend(points[i % points.count], points[(i + 1) % points.count], index - Double(i))
    }
}
