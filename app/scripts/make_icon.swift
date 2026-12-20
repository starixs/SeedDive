#!/usr/bin/env swift
// From the repository root: swift app/scripts/make_icon.swift --all
// Renders the native macOS iconset, the Windows multi-resolution icon, a
// freedesktop SVG, WiX installer artwork and a 512 px preview using the
// Starixs StarDive emblem. No network or third-party renderer.
import AppKit
import CoreGraphics
import Foundation

let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
let args = CommandLine.arguments.dropFirst()
let outURL = args.first(where: { !$0.hasPrefix("-") }).map { URL(fileURLWithPath: $0) }
    ?? root.appendingPathComponent("app/Resources/AppIcon.icns")
let source = root.appendingPathComponent("app/Resources/StarDive/Orbit.png")
guard let badgeArtwork = NSBitmapImageRep(data: try Data(contentsOf: source))?.cgImage else {
    fatalError("Missing StarDive badge artwork at \(source.path).")
}
let cs = CGColorSpace(name: CGColorSpace.sRGB)!
func color(_ hex: UInt32, _ alpha: CGFloat = 1) -> CGColor {
    CGColor(colorSpace: cs, components: [CGFloat((hex >> 16) & 255) / 255, CGFloat((hex >> 8) & 255) / 255,
                                        CGFloat(hex & 255) / 255, alpha])!
}
func tile(in box: CGRect) -> CGPath {
    let shape = CGMutablePath()
    func rounded(_ component: Double) -> Double { pow(abs(component), 0.46) * (component < 0 ? -1 : 1) }
    for i in 0...320 {
        let angle = 2 * Double.pi * Double(i) / 320
        let p = CGPoint(x: box.midX + box.width/2 * rounded(cos(angle)),
                        y: box.midY + box.height/2 * rounded(sin(angle)))
        if i == 0 { shape.move(to: p) } else { shape.addLine(to: p) }
    }
    shape.closeSubpath()
    return shape
}

/// Official Starixs emblem normalized to 0...100 (Y-down), matching SeedMark.swift.
func starixsEmblemPath() -> CGPath {
    let path = CGMutablePath()
    func p(_ x: CGFloat, _ y: CGFloat) -> CGPoint { CGPoint(x: x, y: y) }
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

let emblem = starixsEmblemPath()

func icon(at pixels: Int) -> Data {
    let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: pixels, pixelsHigh: pixels, bitsPerSample: 8,
                               samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    let context = NSGraphicsContext(bitmapImageRep: rep)!.cgContext
    let p = CGFloat(pixels)
    context.setShouldAntialias(true)
    context.interpolationQuality = .high
    context.translateBy(x: 0, y: p)
    context.scaleBy(x: p / 1024, y: -p / 1024)
    let small = pixels < 64
    let pad: CGFloat = small ? 62 : 96
    let frame = CGRect(x: pad, y: pad, width: 1024 - 2*pad, height: 1024 - 2*pad)
    let shape = tile(in: frame)
    context.saveGState()
    context.setShadow(offset: CGSize(width: 0, height: -p * 0.016), blur: p * 0.026, color: color(0x000000, 0.34))
    context.setFillColor(color(0x14151B))
    context.addPath(shape)
    context.fillPath()
    context.restoreGState()
    context.saveGState()
    context.addPath(shape)
    context.clip()
    let base = CGGradient(colorsSpace: cs, colors: [color(0x22242C), color(0x15161C), color(0x0D0E13)] as CFArray,
                          locations: [0, 0.48, 1])!
    context.drawLinearGradient(base, start: .init(x: 240, y: 96), end: .init(x: 784, y: 940),
                               options: [.drawsBeforeStartLocation, .drawsAfterEndLocation])
    if !small {
        let sheen = CGGradient(colorsSpace: cs, colors: [color(0xFFFFFF, 0.11), color(0xFFFFFF, 0.0)] as CFArray,
                               locations: [0, 1])!
        context.drawRadialGradient(sheen, startCenter: .init(x: 360, y: 240), startRadius: 0,
                                   endCenter: .init(x: 360, y: 240), endRadius: 560, options: [])
    }
    let glyphSide: CGFloat = small ? 660 : 570
    let glyphOrigin = (1024 - glyphSide) / 2
    context.saveGState()
    if !small {
        context.setShadow(offset: CGSize(width: 0, height: -p * 0.012), blur: p * 0.022, color: color(0x000000, 0.35))
    }
    context.translateBy(x: glyphOrigin, y: glyphOrigin)
    context.scaleBy(x: glyphSide / 100, y: glyphSide / 100)
    context.setFillColor(color(0xF0F0ED))
    context.addPath(emblem)
    context.fillPath()
    context.restoreGState()
    context.restoreGState()
    context.addPath(shape)
    context.setStrokeColor(color(0xFFFFFF, small ? 0.14 : 0.18))
    context.setLineWidth(max(1.8, 360 / p))
    context.strokePath()
    return rep.representation(using: .png, properties: [:])!
}

let fm = FileManager.default
let tmp = fm.temporaryDirectory.appendingPathComponent("StarDive-\(UUID().uuidString).iconset")
try fm.createDirectory(at: tmp, withIntermediateDirectories: true)
defer { try? fm.removeItem(at: tmp) }
var images = [Int:Data]()
for px in [16,24,32,48,64,128,256,512,1024] { images[px] = icon(at: px) }
for pt in [16,32,128,256,512] {
    for factor in [1,2] {
        let name = "icon_\(pt)x\(pt)" + (factor == 2 ? "@2x" : "") + ".png"
        try images[pt * factor]!.write(to: tmp.appendingPathComponent(name))
    }
}
try fm.createDirectory(at: outURL.deletingLastPathComponent(), withIntermediateDirectories: true)
let proc = Process()
proc.executableURL = URL(fileURLWithPath: "/usr/bin/iconutil")
proc.arguments = ["-c", "icns", tmp.path, "-o", outURL.path]
try proc.run()
proc.waitUntilExit()
guard proc.terminationStatus == 0 else { fatalError("iconutil failed with \(proc.terminationStatus)") }
print("Wrote \(outURL.path)")

if args.contains("--all") {
    let sizes = [16,24,32,48,64,128,256]
    var ico = Data()
    func append(_ n: Int, count: Int = 2) {
        for i in 0..<count { ico.append(UInt8(truncatingIfNeeded: n >> (i * 8))) }
    }
    append(0); append(1); append(sizes.count)
    var offset = 6 + 16 * sizes.count
    for px in sizes {
        let data = images[px]!
        append(px, count: 1); append(px, count: 1); append(0)
        append(1); append(32); append(data.count, count: 4); append(offset, count: 4)
        offset += data.count
    }
    for px in sizes { ico.append(images[px]!) }
    try ico.write(to: root.appendingPathComponent("clients/windows/packaging/StarDive.ico"))
    try images[512]!.write(to: root.appendingPathComponent("assets/stardive-mark.png"))
    let svg = ##"""
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" width="128" height="128">
      <title>StarDive</title>
      <defs>
        <linearGradient id="tile" x1="18%" y1="4%" x2="82%" y2="96%">
          <stop offset="0%" stop-color="#22242c"/>
          <stop offset="48%" stop-color="#15161c"/>
          <stop offset="100%" stop-color="#0d0e13"/>
        </linearGradient>
      </defs>
      <rect x="7" y="7" width="114" height="114" rx="28" fill="url(#tile)" stroke="#383b46" stroke-width="1"/>
      <g transform="translate(28,28) scale(0.72)">
        <path fill="#f0f0ed" d="M46.41 2.39 C18.94 6.39 0.89 36.7 10.16 63.3 C10.95 65.52 11.1 65.48 15.05 61.58 C20.34 56.39 20.5 56.11 19.7 53.65 C17.22 45.73 19.74 32.48 25.39 24.07 C40.99 0.83 71.56 0.39 89.24 23.11 C90.76 25.04 89.86 23.18 87.96 20.37 C78.72 6.85 62.89 0 46.41 2.39 Z M76.54 23.18 C75.74 25.95 74.22 27.74 71.67 29.03 C69.6 30.02 69.07 30.71 70.32 30.71 C72.68 30.71 75.62 33.9 76.82 37.71 C77.07 38.47 77.73 38.54 77.73 37.81 C77.73 35.8 80.7 32.24 83.36 31.07 C85.24 30.23 85.4 29.83 83.98 29.51 C81.54 28.99 78.35 25.52 77.87 22.87 C77.52 21.09 77.14 21.2 76.54 23.18 Z M53.68 21.96 C48.95 22.94 39.67 25.36 39.67 25.56 C39.67 25.74 40.6 25.88 41.76 25.88 C45.21 25.88 47.17 27.05 46.77 28.89 C46.59 29.72 39.47 40.03 26.04 58.91 C21.92 64.68 17.88 69 15.22 70.49 C13.35 71.54 13.35 71.5 15.67 75.2 C18.43 79.67 17.99 79.42 21.76 78.14 C30.58 75.06 30.99 74.58 50.22 46.28 C52.47 42.97 55.92 37.96 57.87 35.18 C63.95 26.5 64.3 25.74 62.99 23.84 C61.77 22.1 57.25 21.2 53.68 21.96 Z M91.05 38.95 C87.72 41.66 77.41 49.36 74.79 51.13 C67.93 55.72 67.21 55.35 60.95 43.59 C59.66 41.23 59.91 41.09 56.39 46.17 C50.04 55.38 50.43 53.72 53.68 58.94 C59.87 68.81 64.27 68.31 81.15 55.86 C83.94 53.79 84.02 53.79 83.75 56.55 C83.32 60.68 81.98 65.25 79.8 69.64 C69.07 91.46 46.31 97.89 25.28 85.03 C21.95 83 22.1 83.78 25.55 86.66 C38.87 97.75 55.04 100 69.93 92.84 C88.07 84.13 99.11 61.74 94.87 42.14 C93.67 36.59 93.81 36.7 91.05 38.95 Z"/>
      </g>
    </svg>
    """##
    try (svg + "\n").write(to: root.appendingPathComponent("clients/linux/packaging/stardive.svg"), atomically: true, encoding: .utf8)
}
if let output = ProcessInfo.processInfo.environment["STARDIVE_ICON_PREVIEW"]
    ?? ProcessInfo.processInfo.environment["SEEDDIVE_ICON_PREVIEW"]
    ?? ProcessInfo.processInfo.environment["FREEFALL_ICON_PREVIEW"] {
    try images[512]!.write(to: URL(fileURLWithPath: output), options: .atomic)
}

// WiX displays these without scaling at 96 dpi. Keep the built-in title,
// license and navigation regions empty. These are uncompressed 24-bit BMPs.
func installerArtwork(banner: Bool) throws {
    let width = 493
    let height = banner ? 58 : 312
    let stride = width * 4
    let cg = CGContext(data: nil, width: width, height: height, bitsPerComponent: 8, bytesPerRow: stride, space: cs,
                       bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue)!
    cg.setFillColor(color(0xFFFFFF))
    cg.fill(CGRect(x: 0, y: 0, width: width, height: height))
    cg.interpolationQuality = .high
    let center = CGPoint(x: banner ? 456 : 79, y: banner ? 29 : 169)
    let area = CGRect(x: banner ? 324 : 0, y: 0, width: 169, height: height)
    let tint = CGGradient(colorsSpace: cs, colors: [color(0xFFFFFF), color(0xF1F3F8), color(0xE1E5EF)] as CFArray,
                          locations: [0, 0.55, 1])!
    cg.saveGState()
    cg.clip(to: area)
    cg.drawLinearGradient(tint,
                          start: CGPoint(x: banner ? 324 : 169, y: Double(height) * 0.3),
                          end: CGPoint(x: banner ? 493 : 0, y: Double(height) * 0.3), options: [])
    cg.saveGState()
    cg.translateBy(x: center.x, y: center.y)
    cg.rotate(by: .pi / 5)
    for i in 0..<4 {
        let radius = CGFloat(banner ? 36 + i * 11 : 78 + i * 23)
        cg.setLineWidth(0.65)
        cg.setStrokeColor(color(0x181A22, 0.14))
        cg.strokeEllipse(in: CGRect(x: -radius, y: -radius * 0.68, width: 2 * radius, height: radius * 1.36))
    }
    cg.restoreGState()
    let side: CGFloat = banner ? 46 : 128
    cg.setShadow(offset: CGSize(width: 0, height: banner ? -1 : -5), blur: banner ? 3 : 10, color: color(0x000000, 0.22))
    cg.draw(badgeArtwork, in: CGRect(x: center.x - side / 2, y: center.y - side / 2, width: side, height: side))
    cg.restoreGState()
    let padded = (width * 3 + 3) & ~3
    var bmp = Data([0x42, 0x4d])
    func number(_ value: Int, _ length: Int = 4) {
        for byte in 0..<length { bmp.append(UInt8(truncatingIfNeeded: value >> (8 * byte))) }
    }
    number(54 + padded * height); number(0); number(54)
    number(40); number(width); number(height); number(1,2); number(24,2); number(0)
    number(padded * height); number(3780); number(3780); number(0); number(0)
    let rgba = cg.data!.bindMemory(to: UInt8.self, capacity: stride * height)
    for row in (0..<height).reversed() {
        for x in 0..<width {
            let i = row * stride + x * 4
            bmp.append(rgba[i + 2])
            bmp.append(rgba[i + 1])
            bmp.append(rgba[i])
        }
        for _ in (width * 3)..<padded { bmp.append(0) }
    }
    let name = banner ? "StarDiveBanner.bmp" : "StarDiveDialog.bmp"
    try bmp.write(to: root.appendingPathComponent("clients/windows/packaging/" + name), options: .atomic)
}

if args.contains("--all") {
    try installerArtwork(banner: true)
    try installerArtwork(banner: false)
}
