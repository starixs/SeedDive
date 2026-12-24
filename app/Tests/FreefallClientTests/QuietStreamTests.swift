import CoreMedia
import CoreVideo
import ScreenCaptureKit
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Public #1307: on a quiet 1x external display ScreenCaptureKit sent no
/// callbacks for 8.9 s, and the heartbeat ran only inside a callback.
/// The watchdog requests fresh pixels when no frame went out for a whole
/// heartbeat, even if callbacks arrived without images.
@Suite struct QuietStreamTests {
    final class Box: @unchecked Sendable {
        var frames: [CapturedFrame] = []
        var asked = 0
        var pending: ((CVPixelBuffer?) -> Void)?
    }

    /// A capturer on SecureFieldMaskTests' 80x60 pt area, nothing to mask,
    /// whose last frame was sent `quiet` seconds ago.
    func capturer(quiet: Double, answer: Bool = true) throws -> (ScreenCapturer, Box) {
        let box = Box()
        let c = ScreenCapturer(options: CaptureOptions(), clock: SessionClock()) { box.frames.append($0) }
        c.display = SecureFieldMaskTests.area
        c.fullDisplay = SecureFieldMaskTests.area
        c.secureFields = { _ in .mask([]) }
        let now = c.clock.now()
        c.lastSent = now - quiet
        let pb = try SecureFieldMaskTests.white()
        c.snapshot = { cfg, done in
            box.asked += 1
            #expect(cfg.width == 160 && cfg.height == 120)  // the stream's own configuration
            if answer { done(pb) } else { box.pending = done }
        }
        return (c, box)
    }

    /// Wait until what the capture queue was given has run.
    func drain(_ c: ScreenCapturer) { c.queue.sync {} }

    @Test func aSilentStreamGetsAFreshPictureAsAHeartbeat() throws {
        let (c, box) = try capturer(quiet: 1.5)
        let before = c.clock.now()
        c.quietTick()
        drain(c)
        #expect(box.asked == 1)
        let frame = try #require(box.frames.first)
        // Dated no earlier than the request: new pixels, not an old frame re-stamped.
        let captured = try #require(frame.captured)
        #expect(captured >= before && captured <= frame.ts)
        #expect(c.framesSeen == 1 && c.framesSent == 1)
        // Sent just now: no second request until another heartbeat passes.
        c.quietTick()
        drain(c)
        #expect(box.asked == 1 && box.frames.count == 1)
    }

    @Test func aClearedLinkedHoldRequestsFreshPixelsOnceAndStillChecksTheMask() throws {
        let (c, box) = try capturer(quiet: 0)
        let start = c.clock.now()
        c.quietTick(afterHold: true)
        drain(c)
        c.quietTick(afterHold: true)
        drain(c)
        #expect(box.frames.count == 1 && box.asked == 1)
        #expect(try #require(box.frames.first?.captured) >= start)
        let (held, second) = try capturer(quiet: 0)
        held.secureFields = { _ in .hold(.noAccess) }
        held.quietTick(afterHold: true)
        drain(held)
        #expect(second.asked == 1 && second.frames.isEmpty)
    }

    /// A callback on a still app window can have a valid sample but no pixels.
    /// No real display or stream start is needed to exercise that delegate path.
    func emptyCallback(_ c: ScreenCapturer) throws {
        var sample: CMSampleBuffer?
        let status = CMSampleBufferCreate(
            allocator: kCFAllocatorDefault, dataBuffer: nil, dataReady: true, makeDataReadyCallback: nil,
            refcon: nil, formatDescription: nil, sampleCount: 0, sampleTimingEntryCount: 0,
            sampleTimingArray: nil, sampleSizeEntryCount: 0, sampleSizeArray: nil, sampleBufferOut: &sample)
        try #require(status == noErr)
        let sb = try #require(sample)
        try #require(sb.isValid && sb.imageBuffer == nil)
        let stream = SCStream(filter: SCContentFilter(), configuration: SCStreamConfiguration(), delegate: nil)
        c.stream(stream, didOutputSampleBuffer: sb, of: .screen)
    }

    @Test func emptyCallbacksCannotSuppressOrDiscardAQuietStreamSnapshot() throws {
        let (c, box) = try capturer(quiet: 1.5, answer: false)
        try emptyCallback(c)
        c.quietTick()
        #expect(box.asked == 1)

        let (d, pending) = try capturer(quiet: 1.5, answer: false)
        d.quietTick()
        let answer = try #require(pending.pending)
        try emptyCallback(d)
        answer(try SecureFieldMaskTests.white())
        drain(d)
        #expect(pending.frames.count == 1 && !d.snapshotPending)
    }

    @Test func aRecentFrameNeedsNoSnapshot() throws {
        let (d, dbox) = try capturer(quiet: 1.5)
        d.lastSent = d.clock.now()  // a frame just went out
        d.quietTick()
        let (e, ebox) = try capturer(quiet: 0.2)  // under a heartbeat
        e.quietTick()
        drain(d); drain(e)
        #expect(dbox.asked == 0 && ebox.asked == 0)
    }

    @Test func oneRequestAtATimeAndANewerFrameWins() throws {
        let (c, box) = try capturer(quiet: 1.5, answer: false)
        c.quietTick()
        c.quietTick()  // still waiting for the first
        #expect(box.asked == 1)
        let pb = try SecureFieldMaskTests.white()
        var description: CMVideoFormatDescription?
        let formatStatus = CMVideoFormatDescriptionCreateForImageBuffer(
            allocator: kCFAllocatorDefault, imageBuffer: pb, formatDescriptionOut: &description)
        try #require(formatStatus == noErr)
        var sample: CMSampleBuffer?
        var timing = CMSampleTimingInfo(duration: .invalid, presentationTimeStamp: .zero, decodeTimeStamp: .invalid)
        let status = CMSampleBufferCreateReadyWithImageBuffer(
            allocator: kCFAllocatorDefault, imageBuffer: pb, formatDescription: try #require(description),
            sampleTiming: &timing, sampleBufferOut: &sample)
        try #require(status == noErr)
        let stream = SCStream(filter: SCContentFilter(), configuration: SCStreamConfiguration(), delegate: nil)
        c.stream(stream, didOutputSampleBuffer: try #require(sample), of: .screen)
        #expect(box.frames.count == 1)
        box.pending?(pb)
        drain(c)
        #expect(box.frames.count == 1 && c.framesSeen == 1 && !c.snapshotPending)
    }

    /// The system stopped the stream: its silence is not a quiet screen.
    @Test func aStreamTheSystemStoppedIsNoLongerWatched() throws {
        let (c, _) = try capturer(quiet: 0)
        var stops = 0
        c.onStop = { _ in stops += 1 }
        c.startWatchdog()
        #expect(c.watchdog != nil)
        c.streamStopped(NSError(domain: "SCStreamErrorDomain", code: -3815))
        drain(c)
        #expect(c.watchdog == nil && stops == 1 && !c.stopped)
    }

    @Test func theSnapshotGoesThroughTheSameMaskAndHolds() throws {
        let (c, box) = try capturer(quiet: 1.5)
        c.secureFields = { _ in .hold(.focusedUnknown) }
        c.quietTick()
        drain(c)
        #expect(box.asked == 1 && box.frames.isEmpty)  // held like any frame
        let (s, sbox) = try capturer(quiet: 1.5)
        s.stop()
        s.quietTick()
        drain(s)
        #expect(sbox.asked == 0 && sbox.frames.isEmpty)
        // A snapshot that failed sends nothing and allows the next try.
        let (f, fbox) = try capturer(quiet: 1.5)
        f.snapshot = { _, done in fbox.asked += 1; done(nil) }
        f.quietTick()
        drain(f)
        #expect(fbox.asked == 1 && fbox.frames.isEmpty && !f.snapshotPending)
    }

    @Test func inspectSnapshotCapturesHigherMaxEdgeWithoutChangingCruiseStream() throws {
        let box = Box()
        var opts = CaptureOptions()
        opts.maxEdge = 1280
        let c = ScreenCapturer(options: opts, clock: SessionClock()) { box.frames.append($0) }
        let retina = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1440, heightPt: 900, scale: 2)
        c.display = retina
        c.fullDisplay = retina
        c.secureFields = { _ in .mask([]) }
        var seenSizes: [(Int, Int)] = []
        c.snapshot = { cfg, done in
            box.asked += 1
            seenSizes.append((cfg.width, cfg.height))
            var pb: CVPixelBuffer?
            let status = CVPixelBufferCreate(
                kCFAllocatorDefault, cfg.width, cfg.height, kCVPixelFormatType_32BGRA, nil, &pb
            )
            #expect(status == kCVReturnSuccess)
            done(pb)
        }
        c.requestInspectSnapshot(maxEdge: 2048)
        drain(c)
        drain(c)
        #expect(box.asked == 1)
        #expect(seenSizes.count == 1 && seenSizes[0] == (2048, 1280))
        let frame = try #require(box.frames.first)
        #expect(frame.width == 2048 && frame.height == 1280)
        // Cruise configuration remains at 1280.
        let cruiseCfg = c.configuration(for: retina)
        #expect(cruiseCfg.width == 1280 && cruiseCfg.height == 800)
    }

    @Test func inspectSnapshotUsesHigherJPEGQualityThanCruise() throws {
        let box = Box()
        var opts = CaptureOptions()
        opts.maxEdge = 1280
        opts.jpegQuality = 0.7
        opts.inspectJPEGQuality = 0.9
        let c = ScreenCapturer(options: opts, clock: SessionClock()) { box.frames.append($0) }
        let area = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 640, heightPt: 400, scale: 2)
        c.display = area
        c.fullDisplay = area
        c.secureFields = { _ in .mask([]) }

        var pb: CVPixelBuffer?
        try #require(CVPixelBufferCreate(kCFAllocatorDefault, 1280, 800, kCVPixelFormatType_32BGRA, nil, &pb) == kCVReturnSuccess)
        let buffer = try #require(pb)
        CVPixelBufferLockBaseAddress(buffer, [])
        if let base = CVPixelBufferGetBaseAddress(buffer)?.assumingMemoryBound(to: UInt8.self) {
            let bpr = CVPixelBufferGetBytesPerRow(buffer)
            for y in 0..<800 {
                for x in 0..<1280 {
                    let offset = y * bpr + x * 4
                    base[offset] = UInt8((x * 13 + y * 7) & 0xFF)
                    base[offset + 1] = UInt8((x * 5 ^ y * 11) & 0xFF)
                    base[offset + 2] = UInt8((x * 17 + y * 3) & 0xFF)
                    base[offset + 3] = 255
                }
            }
        }
        CVPixelBufferUnlockBaseAddress(buffer, [])

        c.emit(buffer, width: 1280, height: 800, changed: [], area: area)
        let cruiseBytes = try #require(box.frames.last?.jpeg.count)
        c.snapshot = { _, done in done(buffer) }
        c.requestInspectSnapshot(maxEdge: 1280)
        drain(c)
        drain(c)
        let inspectBytes = try #require(box.frames.last?.jpeg.count)
        #expect(box.frames.count == 2)
        #expect(inspectBytes > cruiseBytes)
    }
}
