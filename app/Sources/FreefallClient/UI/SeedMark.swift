import AppKit
import FreefallCore
import SwiftUI

/// The open arc is repeated through half a turn around the focus point.
/// Keep the eye of the mark open even in the 16 pt menu-bar variant.
public struct SeedOrbit: Shape {
    public init() {}
    public func path(in r: CGRect) -> Path {
        let k = min(r.width, r.height) / 100
        func p(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CGPoint(x: r.midX + (x-50) * k, y: r.midY + (y-50) * k)
        }
        var path = Path()
        path.move(to: p(18, 62))
        path.addCurve(to: p(45, 6), control1: p(8, 36), control2: p(21, 15))
        path.addCurve(to: p(85, 35), control1: p(65, -1), control2: p(83, 11))
        path.addCurve(to: p(79, 38), control1: p(86, 39), control2: p(83, 40))
        path.addCurve(to: p(24, 61), control1: p(54, 20), control2: p(28, 36))
        path.addCurve(to: p(18, 62), control1: p(23, 66), control2: p(20, 67))
        path.closeSubpath()
        return path
    }
}

/// The official Starixs emblem (normalized to 0...100), used across the app mark,
/// menu bar icon, and canvas annotations.
public struct StarixsEmblem: Shape {
    public init() {}
    public func path(in r: CGRect) -> Path {
        let k = min(r.width, r.height) / 100
        func p(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
            CGPoint(x: r.midX + (x - 50) * k, y: r.midY + (y - 50) * k)
        }
        var path = Path()
        path.move(to: p(46.41, 2.39))
        path.addCurve(to: p(10.16, 63.3), control1: p(18.94, 6.39), control2: p(0.89, 36.7))
        path.addCurve(to: p(15.05, 61.58), control1: p(10.95, 65.52), control2: p(11.1, 65.48))
        path.addCurve(to: p(19.7, 53.65), control1: p(20.34, 56.39), control2: p(20.5, 56.11))
        path.addCurve(to: p(25.39, 24.07), control1: p(17.22, 45.73), control2: p(19.74, 32.48))
        path.addCurve(to: p(89.24, 23.11), control1: p(40.99, 0.83), control2: p(71.56, 0.39))
        path.addCurve(to: p(87.96, 20.37), control1: p(90.76, 25.04), control2: p(89.86, 23.18))
        path.addCurve(to: p(46.41, 2.39), control1: p(78.72, 6.85), control2: p(62.89, 0))
        path.closeSubpath()
        path.move(to: p(76.54, 23.18))
        path.addCurve(to: p(71.67, 29.03), control1: p(75.74, 25.95), control2: p(74.22, 27.74))
        path.addCurve(to: p(70.32, 30.71), control1: p(69.6, 30.02), control2: p(69.07, 30.71))
        path.addCurve(to: p(76.82, 37.71), control1: p(72.68, 30.71), control2: p(75.62, 33.9))
        path.addCurve(to: p(77.73, 37.81), control1: p(77.07, 38.47), control2: p(77.73, 38.54))
        path.addCurve(to: p(83.36, 31.07), control1: p(77.73, 35.8), control2: p(80.7, 32.24))
        path.addCurve(to: p(83.98, 29.51), control1: p(85.24, 30.23), control2: p(85.4, 29.83))
        path.addCurve(to: p(77.87, 22.87), control1: p(81.54, 28.99), control2: p(78.35, 25.52))
        path.addCurve(to: p(76.54, 23.18), control1: p(77.52, 21.09), control2: p(77.14, 21.2))
        path.closeSubpath()
        path.move(to: p(53.68, 21.96))
        path.addCurve(to: p(39.67, 25.56), control1: p(48.95, 22.94), control2: p(39.67, 25.36))
        path.addCurve(to: p(41.76, 25.88), control1: p(39.67, 25.74), control2: p(40.6, 25.88))
        path.addCurve(to: p(46.77, 28.89), control1: p(45.21, 25.88), control2: p(47.17, 27.05))
        path.addCurve(to: p(26.04, 58.91), control1: p(46.59, 29.72), control2: p(39.47, 40.03))
        path.addCurve(to: p(15.22, 70.49), control1: p(21.92, 64.68), control2: p(17.88, 69))
        path.addCurve(to: p(15.67, 75.2), control1: p(13.35, 71.54), control2: p(13.35, 71.5))
        path.addCurve(to: p(21.76, 78.14), control1: p(18.43, 79.67), control2: p(17.99, 79.42))
        path.addCurve(to: p(50.22, 46.28), control1: p(30.58, 75.06), control2: p(30.99, 74.58))
        path.addCurve(to: p(57.87, 35.18), control1: p(52.47, 42.97), control2: p(55.92, 37.96))
        path.addCurve(to: p(62.99, 23.84), control1: p(63.95, 26.5), control2: p(64.3, 25.74))
        path.addCurve(to: p(53.68, 21.96), control1: p(61.77, 22.1), control2: p(57.25, 21.2))
        path.closeSubpath()
        path.move(to: p(91.05, 38.95))
        path.addCurve(to: p(74.79, 51.13), control1: p(87.72, 41.66), control2: p(77.41, 49.36))
        path.addCurve(to: p(60.95, 43.59), control1: p(67.93, 55.72), control2: p(67.21, 55.35))
        path.addCurve(to: p(56.39, 46.17), control1: p(59.66, 41.23), control2: p(59.91, 41.09))
        path.addCurve(to: p(53.68, 58.94), control1: p(50.04, 55.38), control2: p(50.43, 53.72))
        path.addCurve(to: p(81.15, 55.86), control1: p(59.87, 68.81), control2: p(64.27, 68.31))
        path.addCurve(to: p(83.75, 56.55), control1: p(83.94, 53.79), control2: p(84.02, 53.79))
        path.addCurve(to: p(79.8, 69.64), control1: p(83.32, 60.68), control2: p(81.98, 65.25))
        path.addCurve(to: p(25.28, 85.03), control1: p(69.07, 91.46), control2: p(46.31, 97.89))
        path.addCurve(to: p(25.55, 86.66), control1: p(21.95, 83), control2: p(22.1, 83.78))
        path.addCurve(to: p(69.93, 92.84), control1: p(38.87, 97.75), control2: p(55.04, 100))
        path.addCurve(to: p(94.87, 42.14), control1: p(88.07, 84.13), control2: p(99.11, 61.74))
        path.addCurve(to: p(91.05, 38.95), control1: p(93.67, 36.59), control2: p(93.81, 36.7))
        path.closeSubpath()
        return path
    }
}

public struct SeedMark: View {
    public var size: CGFloat
    public var monochrome: Bool
    public init(size: CGFloat = 22, monochrome: Bool = false) {
        self.size = size
        self.monochrome = monochrome
    }
    public static func emblemPath(in rect: CGRect) -> Path {
        StarixsEmblem().path(in: rect)
    }
    public var body: some View {
        ZStack {
            if monochrome {
                StarixsEmblem()
            } else {
                let radius = size * 0.24
                RoundedRectangle(cornerRadius: radius, style: .continuous)
                    .fill(LinearGradient(colors: [Color(nsColor: NSColor(hex: 0x22242C)),
                                                  Color(nsColor: NSColor(hex: 0x101116))],
                                         startPoint: .topLeading, endPoint: .bottomTrailing))
                    .overlay(RoundedRectangle(cornerRadius: radius, style: .continuous)
                        .stroke(Color.white.opacity(0.16), lineWidth: max(0.75, size * 0.028)))
                StarixsEmblem()
                    .fill(Color(nsColor: NSColor(hex: 0xF0F0ED)))
                    .padding(size * 0.16)
            }
        }
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }

    public static func menuIcon(active: Bool) -> NSImage {
        let image = NSImage(size: NSSize(width: 18, height: 18), flipped: true) { _ in
            guard let ctx = NSGraphicsContext.current?.cgContext else { return false }
            ctx.setFillColor(NSColor.black.cgColor)
            let box = active ? CGRect(x: 0.5, y: 0.5, width: 15.5, height: 15.5) : CGRect(x: 1, y: 1, width: 16, height: 16)
            ctx.addPath(StarixsEmblem().path(in: box).cgPath)
            ctx.fillPath()
            if active {
                ctx.fillEllipse(in: CGRect(x: 13.6, y: 13.6, width: 3.6, height: 3.6))
            }
            return true
        }
        image.isTemplate = true
        return image
    }
}

public struct SeedWordmark: View {
    private let size: CGFloat
    public init(size: CGFloat = 20) { self.size = size }
    public var body: some View {
        HStack(spacing: size * 0.32) {
            SeedMark(size: size * 1.28)
            Text("SeedDive").font(.custom("AvenirNext-DemiBold", size: size))
                .tracking(-size * 0.044)
                .foregroundStyle(Theme.Palette.ink)
        }.fixedSize().accessibilityElement(children: .combine)
    }
}
