import CoreGraphics
import CoreVideo
import Foundation
import Metal
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite struct MetalTileDiffTests {
    private static func makePixelBuffer(
        width: Int,
        height: Int,
        ioSurface: Bool,
        fill: (Int, Int) -> (r: UInt8, g: UInt8, b: UInt8)
    ) throws -> CVPixelBuffer {
        var attrs: [String: Any] = [
            kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA,
            kCVPixelBufferWidthKey as String: width,
            kCVPixelBufferHeightKey as String: height,
            kCVPixelBufferMetalCompatibilityKey as String: true,
        ]
        if ioSurface {
            attrs[kCVPixelBufferIOSurfacePropertiesKey as String] = [:] as [String: Any]
        }
        var pb: CVPixelBuffer?
        let status = CVPixelBufferCreate(kCFAllocatorDefault, width, height, kCVPixelFormatType_32BGRA, attrs as CFDictionary, &pb)
        try #require(status == kCVReturnSuccess)
        let buffer = try #require(pb)
        CVPixelBufferLockBaseAddress(buffer, [])
        defer { CVPixelBufferUnlockBaseAddress(buffer, []) }
        let base = try #require(CVPixelBufferGetBaseAddress(buffer)).assumingMemoryBound(to: UInt8.self)
        let bpr = CVPixelBufferGetBytesPerRow(buffer)
        for y in 0..<height {
            let row = base + y * bpr
            for x in 0..<width {
                let c = fill(x, y)
                let o = x * 4
                row[o + 0] = c.b
                row[o + 1] = c.g
                row[o + 2] = c.r
                row[o + 3] = 255
            }
        }
        return buffer
    }

    @Test(arguments: [true, false])
    func metalAndCPUFallbackProduceBitIdenticalGridAndDiffRatios(ioSurface: Bool) throws {
        let width = 640
        let height = 400
        let pbA = try Self.makePixelBuffer(width: width, height: height, ioSurface: ioSurface) { x, y in
            (UInt8((x * 5 + y * 3) & 0xFF), UInt8((x * 2 ^ y * 7) & 0xFF), UInt8((x + y * 11) & 0xFF))
        }
        let pbB = try Self.makePixelBuffer(width: width, height: height, ioSurface: ioSurface) { x, y in
            if x >= 200 && x < 400 && y >= 100 && y < 250 {
                return (230, 30, 20)
            }
            return (UInt8((x * 5 + y * 3) & 0xFF), UInt8((x * 2 ^ y * 7) & 0xFF), UInt8((x + y * 11) & 0xFF))
        }

        let gpu = MetalTileDiffer()
        let cpu = MetalTileDiffer(forceCPU: true)
        if MTLCreateSystemDefaultDevice() != nil {
            #expect(gpu.usesMetal)
        }

        let r1GPU = try #require(gpu.compute(pbA, width: width, height: height))
        let r1CPU = try #require(cpu.compute(pbA, width: width, height: height))
        #expect(r1GPU.rgb == r1CPU.rgb)
        #expect(r1GPU.luma == r1CPU.luma)
        #expect(r1GPU.lumaChangeRatio == 1.0)
        #expect(r1GPU.rgbChangeRatio == 1.0)
        #expect(r1GPU.rgb.count == 3072)
        #expect(r1GPU.luma.count == 1024)
        #expect(r1GPU.base64RGB.count == 4096)
        if gpu.usesMetal {
            #expect(r1GPU.backend == .metal)
        }

        // Uncommitted compute must keep baseline untouched.
        let stillFirst = try #require(gpu.compute(pbA, width: width, height: height))
        #expect(stillFirst.lumaChangeRatio == 1.0)

        gpu.commit(r1GPU)
        cpu.commit(r1CPU)

        // Same frame reports zero change.
        let sameGPU = try #require(gpu.compute(pbA, width: width, height: height))
        #expect(sameGPU.lumaChangeRatio == 0.0)
        #expect(sameGPU.rgbChangeRatio == 0.0)

        // Modified region produces identical change ratios across GPU, CPU, and pure static helper.
        let r2GPU = try #require(gpu.compute(pbB, width: width, height: height))
        let r2CPU = try #require(cpu.compute(pbB, width: width, height: height))
        #expect(r2GPU.rgb == r2CPU.rgb)
        #expect(r2GPU.luma == r2CPU.luma)
        #expect(r2GPU.lumaChangeRatio == r2CPU.lumaChangeRatio)
        #expect(r2GPU.rgbChangeRatio == r2CPU.rgbChangeRatio)
        #expect(r2GPU.lumaChangeRatio > 0.05)
        #expect(r2GPU.rgbChangeRatio >= r2GPU.lumaChangeRatio)

        let staticRatios = MetalTileDiffer.diffRatios(beforeRGB: r1GPU.rgb, afterRGB: r2GPU.rgb)
        #expect(staticRatios.lumaRatio == r2GPU.lumaChangeRatio)
        #expect(staticRatios.rgbRatio == r2GPU.rgbChangeRatio)

        gpu.reset()
        let afterReset = try #require(gpu.compute(pbA, width: width, height: height))
        #expect(afterReset.lumaChangeRatio == 1.0)
    }

    @Test func equalLumaRedToGreenRegistersInRGBRatioOnly() throws {
        // Pure red (255, 0, 0) -> luma 76; green (0, 130, 0) -> luma 76.
        let pbRed = try Self.makePixelBuffer(width: 320, height: 320, ioSurface: true) { _, _ in (255, 0, 0) }
        let pbGreen = try Self.makePixelBuffer(width: 320, height: 320, ioSurface: true) { _, _ in (0, 130, 0) }
        let differ = MetalTileDiffer()
        let r1 = try #require(differ.compute(pbRed, width: 320, height: 320))
        differ.commit(r1)
        let r2 = try #require(differ.compute(pbGreen, width: 320, height: 320))
        #expect(r2.lumaChangeRatio == 0.0)
        #expect(r2.rgbChangeRatio == 1.0)
    }

    @Test func secureFieldRedactionAndPrivateMaskingNeverLeakPixelsIntoTileGrid() throws {
        let width = 320
        let height = 320
        // Frame 1: white background, red inside password rect, blue outside private window.
        let pb1 = try Self.makePixelBuffer(width: width, height: height, ioSurface: true) { x, y in
            if x >= 40 && x < 120 && y >= 40 && y < 120 { return (240, 20, 20) } // password field
            if x >= 220 && y >= 220 { return (20, 40, 240) } // outside private app window
            return (200, 200, 200)
        }
        // Frame 2: password field and outside window flip drastically; visible app area stays identical.
        let pb2 = try Self.makePixelBuffer(width: width, height: height, ioSurface: true) { x, y in
            if x >= 40 && x < 120 && y >= 40 && y < 120 { return (10, 250, 240) } // password changed
            if x >= 220 && y >= 220 { return (250, 240, 10) } // foreign window changed
            return (200, 200, 200)
        }

        let area = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 320, heightPt: 320, scale: 1)
        let redacted = TilePixelRect.redactedRects(fields: [CGRect(x: 40, y: 40, width: 80, height: 80)],
                                                   width: width, height: height, area: area)
        let allowed = TilePixelRect.allowedRects(rects: [[0, 0, 200, 200]], width: width, height: height)

        for forceCPU in [false, true] {
            let differ = MetalTileDiffer(forceCPU: forceCPU)
            // Empty Private-mode allowed list must fail closed.
            #expect(differ.compute(pb1, width: width, height: height, redacted: [], allowed: []) == nil)

            let r1 = try #require(differ.compute(pb1, width: width, height: height, redacted: redacted, allowed: allowed))
            differ.commit(r1)
            let r2 = try #require(differ.compute(pb2, width: width, height: height, redacted: redacted, allowed: allowed))

            // Neither password edits nor out-of-window changes may shift any tile.
            #expect(r1.rgb == r2.rgb)
            #expect(r2.lumaChangeRatio == 0.0)
            #expect(r2.rgbChangeRatio == 0.0)

            // Tile deep inside password field (tile col 7, row 7 -> px 70..80) must be solid black (0,0,0).
            let pwIdx = (7 * 32 + 7) * 3
            #expect(r1.rgb[pwIdx] == 0 && r1.rgb[pwIdx + 1] == 0 && r1.rgb[pwIdx + 2] == 0)
            // Tile outside allowed private window (tile col 25, row 25 -> px 250..260) must be solid black (0,0,0).
            let outIdx = (25 * 32 + 25) * 3
            #expect(r1.rgb[outIdx] == 0 && r1.rgb[outIdx + 1] == 0 && r1.rgb[outIdx + 2] == 0)
            // Tile inside allowed visible area (tile col 15, row 15 -> px 150..160) must reflect (200,200,200).
            let visIdx = (15 * 32 + 15) * 3
            #expect(r1.rgb[visIdx] == 200 && r1.rgb[visIdx + 1] == 200 && r1.rgb[visIdx + 2] == 200)
        }
    }

    @Test func screenCapturerEmitsValidatedTileMetaAndRespectsOptOut() throws {
        var frames: [CapturedFrame] = []
        let capturer = ScreenCapturer(options: CaptureOptions(), clock: SessionClock()) { frames.append($0) }
        let area = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 320, heightPt: 200, scale: 2)
        capturer.display = area
        capturer.fullDisplay = area
        // Mask the top-left quarter as a secure field.
        capturer.secureFields = { _ in .mask([CGRect(x: 0, y: 0, width: 160, height: 100)]) }

        let pb1 = try Self.makePixelBuffer(width: 640, height: 400, ioSurface: true) { x, y in
            if x < 320 && y < 200 { return (240, 20, 20) } // inside password field
            return (180, 180, 180)
        }
        let pb2 = try Self.makePixelBuffer(width: 640, height: 400, ioSurface: true) { x, y in
            if x < 320 && y < 200 { return (20, 240, 20) } // changed ONLY inside password field
            return (180, 180, 180)
        }
        let pb3 = try Self.makePixelBuffer(width: 640, height: 400, ioSurface: true) { x, y in
            if x >= 320 && y >= 200 { return (30, 60, 220) } // changed outside password field
            return (180, 180, 180)
        }

        capturer.emit(pb1, width: 640, height: 400, changed: [0, 0, 640, 400], area: area)
        capturer.emit(pb2, width: 640, height: 400, changed: [], area: area)
        capturer.emit(pb3, width: 640, height: 400, changed: [320, 200, 320, 200], area: area)

        #expect(frames.count == 3)
        let meta1 = frames[0].meta
        let meta2 = frames[1].meta
        let meta3 = frames[2].meta

        let grid1 = try #require(meta1.tile_grid)
        let raw1 = try #require(Data(base64Encoded: grid1))
        #expect(raw1.count == 3072)
        #expect(meta1.tile_diff_ratio == 1.0)
        #expect(meta1.tile_rgb_diff_ratio == 1.0)

        // Password-only edit must report 0% tile diff and identical grid.
        #expect(meta2.tile_grid == grid1)
        #expect(meta2.tile_diff_ratio == 0.0)
        #expect(meta2.tile_rgb_diff_ratio == 0.0)

        // Visible quarter change must report ~25% tiles changed.
        let r3 = try #require(meta3.tile_diff_ratio)
        #expect(r3 >= 0.20 && r3 <= 0.30)

        // Multi-display opt-out emits no tile_grid so DisplayStream metadata stays <= 2048 bytes.
        var segmentedOpts = CaptureOptions()
        segmentedOpts.emitTileGrid = false
        var segmentedFrames: [CapturedFrame] = []
        let segmented = ScreenCapturer(options: segmentedOpts, clock: SessionClock()) { segmentedFrames.append($0) }
        segmented.display = area
        segmented.fullDisplay = area
        segmented.secureFields = { _ in .mask([]) }
        segmented.emit(pb1, width: 640, height: 400, changed: [], area: area)
        #expect(segmentedFrames.count == 1)
        #expect(segmentedFrames[0].meta.tile_grid == nil)
        #expect(segmentedFrames[0].meta.tile_diff_ratio == nil)
        #expect(segmentedFrames[0].meta.tile_rgb_diff_ratio == nil)
    }
}
