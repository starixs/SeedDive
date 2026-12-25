#!/usr/bin/env swift
// Generates the Retina HiDPI background image (1x 600x360 + 2x 1200x720) for
// StarDive.dmg: StarDive.app on the left, subtle arrow pointing right, and a
// dashed drop-target frame around Applications on the right.
//
// Usage:
//   swift scripts/make_dmg_background.swift <output.tiff> [--preview-png <preview.png>]
//
// Uses only macOS built-in CoreGraphics / ImageIO / Foundation (no third-party tools).
import CoreGraphics
import Foundation
import ImageIO
import UniformTypeIdentifiers

let widthPt = 600
let heightPt = 360

// Layout geometry (top-down coordinates matching Finder Iloc positions in dmg_layout.py).
let appCenterX: CGFloat = 162
let appsCenterX: CGFloat = 430
let iconCenterY: CGFloat = 140

let dropBoxWidth: CGFloat = 172
let dropBoxHeight: CGFloat = 168
let dropBoxCenterY: CGFloat = 160  // +20 pt below icon center to equally frame icon + bottom label
let dropBoxRadius: CGFloat = 22

let cs = CGColorSpace(name: CGColorSpace.sRGB)!

func color(_ hex: UInt32, _ alpha: CGFloat = 1) -> CGColor {
    CGColor(
        colorSpace: cs,
        components: [
            CGFloat((hex >> 16) & 255) / 255,
            CGFloat((hex >> 8) & 255) / 255,
            CGFloat(hex & 255) / 255,
            alpha,
        ]
    )!
}

func render(scale: Int) -> CGImage {
    let w = widthPt * scale
    let h = heightPt * scale
    let ctx = CGContext(
        data: nil,
        width: w,
        height: h,
        bitsPerComponent: 8,
        bytesPerRow: w * 4,
        space: cs,
        bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue
    )!

    ctx.setAllowsAntialiasing(true)
    ctx.setShouldAntialias(true)
    ctx.interpolationQuality = .high

    // Flip to top-down coordinates in logical points (600 x 360) so coordinates
    // align 1:1 with Finder's .DS_Store Iloc (x, y) coordinates.
    ctx.translateBy(x: 0, y: CGFloat(h))
    ctx.scaleBy(x: CGFloat(scale), y: -CGFloat(scale))

    // 1. Pure white outer canvas so even a resized or tabbed Finder window
    //    never exposes a hard edge around the 600x360 artwork.
    ctx.setFillColor(color(0xFFFFFF))
    ctx.fill(CGRect(x: 0, y: 0, width: widthPt, height: heightPt))

    // 2. Subtle dashed drop-target card framing the Applications icon on the right.
    let dropRect = CGRect(
        x: appsCenterX - dropBoxWidth / 2,
        y: dropBoxCenterY - dropBoxHeight / 2,
        width: dropBoxWidth,
        height: dropBoxHeight
    )
    let dropPath = CGPath(
        roundedRect: dropRect,
        cornerWidth: dropBoxRadius,
        cornerHeight: dropBoxRadius,
        transform: nil
    )

    ctx.saveGState()
    ctx.addPath(dropPath)
    ctx.setFillColor(color(0xF3F5F8, 1.0))
    ctx.fillPath()

    ctx.addPath(dropPath)
    ctx.setStrokeColor(color(0xC8D0DC, 1.0))
    ctx.setLineWidth(1.5)
    ctx.setLineCap(.round)
    ctx.setLineDash(phase: 0, lengths: [6.5, 5.5])
    ctx.strokePath()
    ctx.restoreGState()

    // 3. Crisp left-to-right drag arrow centered between StarDive and the drop zone.
    //    Left edge of dropRect is 344; right edge of 112pt StarDive icon at 168 is 224.
    //    Optical gap midpoint is (224 + 344) / 2 = 284.
    let gapMidX: CGFloat = (appCenterX + 56 + dropRect.minX) / 2
    let arrowY = iconCenterY
    let shaftHalfLen: CGFloat = 21
    let xStart = gapMidX - shaftHalfLen
    let xEnd = gapMidX + shaftHalfLen
    let headLen: CGFloat = 10.5
    let headHalfH: CGFloat = 9.5

    // Subtle soft pill behind arrow to keep contrast crisp.
    ctx.saveGState()
    let shaftPath = CGMutablePath()
    shaftPath.move(to: CGPoint(x: xStart, y: arrowY))
    shaftPath.addLine(to: CGPoint(x: xEnd - 1.2, y: arrowY))

    let headPath = CGMutablePath()
    headPath.move(to: CGPoint(x: xEnd - headLen, y: arrowY - headHalfH))
    headPath.addLine(to: CGPoint(x: xEnd, y: arrowY))
    headPath.addLine(to: CGPoint(x: xEnd - headLen, y: arrowY + headHalfH))

    let strokeColor = color(0x7B8A9C, 0.92)
    ctx.setStrokeColor(strokeColor)
    ctx.setLineWidth(2.6)
    ctx.setLineCap(.round)
    ctx.setLineJoin(.round)

    ctx.addPath(shaftPath)
    ctx.strokePath()
    ctx.addPath(headPath)
    ctx.strokePath()
    ctx.restoreGState()

    return ctx.makeImage()!
}

func writeMultiResTIFF(image1x: CGImage, image2x: CGImage, to url: URL) throws {
    let dir = url.deletingLastPathComponent()
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    guard let dest = CGImageDestinationCreateWithURL(
        url as CFURL,
        UTType.tiff.identifier as CFString,
        2,
        nil
    ) else {
        fatalError("Could not create TIFF destination at \(url.path)")
    }
    let props1x: [CFString: Any] = [
        kCGImagePropertyDPIWidth: 72,
        kCGImagePropertyDPIHeight: 72,
        kCGImagePropertyTIFFDictionary: [
            kCGImagePropertyTIFFCompression: 5,  // LZW lossless
        ],
    ]
    let props2x: [CFString: Any] = [
        kCGImagePropertyDPIWidth: 144,
        kCGImagePropertyDPIHeight: 144,
        kCGImagePropertyTIFFDictionary: [
            kCGImagePropertyTIFFCompression: 5,
        ],
    ]
    CGImageDestinationAddImage(dest, image1x, props1x as CFDictionary)
    CGImageDestinationAddImage(dest, image2x, props2x as CFDictionary)
    guard CGImageDestinationFinalize(dest) else {
        fatalError("Could not finalize TIFF at \(url.path)")
    }
}

func writePNG(_ image: CGImage, dpi: Int, to url: URL) throws {
    let dir = url.deletingLastPathComponent()
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    guard let dest = CGImageDestinationCreateWithURL(
        url as CFURL,
        UTType.png.identifier as CFString,
        1,
        nil
    ) else {
        fatalError("Could not create PNG destination at \(url.path)")
    }
    let props: [CFString: Any] = [
        kCGImagePropertyDPIWidth: dpi,
        kCGImagePropertyDPIHeight: dpi,
    ]
    CGImageDestinationAddImage(dest, image, props as CFDictionary)
    guard CGImageDestinationFinalize(dest) else {
        fatalError("Could not finalize PNG at \(url.path)")
    }
}

// Parse CLI arguments.
var positional: [String] = []
var previewPNG: String?
var i = 1
let argv = CommandLine.arguments
while i < argv.count {
    let arg = argv[i]
    if arg == "--preview-png" {
        guard i + 1 < argv.count else {
            fputs("error: --preview-png requires a path\n", stderr)
            exit(2)
        }
        previewPNG = argv[i + 1]
        i += 2
    } else if arg == "-h" || arg == "--help" {
        print("usage: swift scripts/make_dmg_background.swift <output.tiff> [--preview-png <preview.png>]")
        exit(0)
    } else {
        positional.append(arg)
        i += 1
    }
}

guard positional.count == 1 else {
    fputs("usage: swift scripts/make_dmg_background.swift <output.tiff> [--preview-png <preview.png>]\n", stderr)
    exit(2)
}

let img1x = render(scale: 1)
let img2x = render(scale: 2)
let outURL = URL(fileURLWithPath: positional[0])
if outURL.pathExtension.lowercased() == "png" {
    try writePNG(img2x, dpi: 144, to: outURL)
} else {
    try writeMultiResTIFF(image1x: img1x, image2x: img2x, to: outURL)
}
if let preview = previewPNG {
    try writePNG(img2x, dpi: 144, to: URL(fileURLWithPath: preview))
}
