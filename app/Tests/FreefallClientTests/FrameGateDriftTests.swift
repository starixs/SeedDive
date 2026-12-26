import CoreVideo
import Testing
@testable import FreefallClient
@testable import FreefallCore

struct FrameGateDriftTests {
    @Test func captureReportsEqualLumaColorChangesButIgnoresChannelNoise() throws {
        let pixels = try SecureFieldMaskTests.white()
        var frames = [CapturedFrame]()
        let capture = ScreenCapturer(options: CaptureOptions(), clock: SessionClock()) { frames.append($0) }
        capture.display = SecureFieldMaskTests.area
        capture.fullDisplay = SecureFieldMaskTests.area
        capture.secureFields = { _ in .mask([]) }

        func send(_ bgra: UInt32) {
            CVPixelBufferLockBaseAddress(pixels, [])
            let base = CVPixelBufferGetBaseAddress(pixels)!
            for y in 40..<80 {
                let row = base.advanced(by: y * CVPixelBufferGetBytesPerRow(pixels)).assumingMemoryBound(to: UInt32.self)
                for x in 60..<100 { row[x] = bgra }
            }
            CVPixelBufferUnlockBaseAddress(pixels, [])
            capture.process(pixels, status: .complete, displayTime: nil, captured: nil)
        }
        capture.queue.sync {
            send(0xFFFF0000) // red and green both have luma 76
            send(0xFF008300)
            send(0xFF038003)
        }
        #expect(frames.count == 2)
        let rect = try #require(frames.last?.changedRect)
        #expect(rect == [60, 39, 40, 41])
    }

    @Test func boundsUseRowExtremesAcrossAllColorPlanes() {
        let cols = FrameGate.cols, rows = FrameGate.rows, cells = cols * rows
        let base = [UInt8](repeating: 80, count: 3 * cells)
        var gate = FrameGate(threshold: 6)
        gate.commit(base)
        var grid = base
        grid[0] = 86
        grid[2 * cells - 1] = 74
        #expect(gate.diff(grid, width: 1280, height: 800) == nil)

        // Both ends of the first changed row count, even with unchanged cells between them.
        grid[8 * cols + 23] = 73
        grid[8 * cols + 108] = 87
        grid[cells + 15 * cols + 79] = 72
        grid[2 * cells + 25 * cols + 57] = 90
        #expect(gate.diff(grid, width: 1280, height: 800) == [115, 40, 430, 90])
        #expect(gate.last == base)
        grid[0] = 87
        grid[3 * cells - 1] = 73
        #expect(gate.feed(grid, width: 1280, height: 800) == [0, 0, 1280, 800])
        #expect(gate.diff(grid, width: 1280, height: 800) == nil)
    }

    @Test func reportsGradualChangesAgainstTheLastChangedFrame() {
        var gate = FrameGate(threshold: 6)
        var grid = [UInt8](repeating: 80, count: FrameGate.cols * FrameGate.rows)
        let changedCell = 10 * FrameGate.cols + 9
        #expect(gate.feed(grid, width: 1280, height: 800) == [0, 0, 1280, 800])

        grid[changedCell] = 84
        #expect(gate.feed(grid, width: 1280, height: 800) == nil)
        grid[changedCell] = 88
        #expect(gate.feed(grid, width: 1280, height: 800) == [45, 50, 5, 5])
        #expect(gate.feed(grid, width: 1280, height: 800) == nil)
    }
}
