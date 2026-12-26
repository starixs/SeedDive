import AudioToolbox
import AVFoundation
import CoreAudio
import CoreVideo
import Foundation
import ScreenCaptureKit
import Testing
@testable import FreefallClient
@testable import FreefallCore

// MARK: - Test Doubles

/// Fake audio backend mirroring `CoreAudioInputBackend`'s `listenerGeneration`
/// invalidation semantics on `stop()` / `removeTap()` and frozen `tapFormat()`.
private final class GenerationTrackingAudioBackend: AudioInputBackend {
    private let lock = NSLock()
    var permission: AVAuthorizationStatus = .authorized
    var hasDevice = true
    var stagedFormat: AVAudioFormat
    var liveSampleRate: Double
    var liveChannels: AVAudioChannelCount
    var liveMatchesOverride: Bool?
    var listenerGeneration: UInt64 = 0
    var startFailuresRemaining = 0
    var zeroSampleRateAttemptsRemaining = 0
    var startCount = 0
    var stopCount = 0
    var selectCount = 0
    var tapHandler: ((AVAudioPCMBuffer) -> Void)?
    var onConfigurationChange: (() -> Void)?
    var onGuardedConfigurationChange: ((@escaping () -> Bool) -> Void)?
    var onRuntimeFailure: ((Error, @escaping () -> Bool) -> Void)?
    var onSelectDevice: (() -> Void)?
    var onStartHook: (() -> Void)?
    var onLiveRouteMatches: (() -> Void)?

    init(rate: Double = 48_000, channels: AVAudioChannelCount = 1) {
        self.stagedFormat = AVAudioFormat(standardFormatWithSampleRate: rate, channels: channels)!
        self.liveSampleRate = rate
        self.liveChannels = channels
    }

    func requestAccess() {}

    func hasInputDevice(_ deviceID: UInt32?) -> Bool {
        lock.withLock { hasDevice }
    }

    func selectDevice(_ deviceID: UInt32?) {
        let hook = lock.withLock { () -> (() -> Void)? in
            selectCount += 1
            if zeroSampleRateAttemptsRemaining > 0 {
                zeroSampleRateAttemptsRemaining -= 1
                stagedFormat = AVAudioFormat()
            } else {
                stagedFormat = AVAudioFormat(standardFormatWithSampleRate: liveSampleRate, channels: liveChannels) ?? AVAudioFormat()
            }
            return onSelectDevice
        }
        hook?()
    }

    /// Deliberately returns the frozen `stagedFormat` (matching `CoreAudioInputBackend.staged?.format`).
    func tapFormat() -> AVAudioFormat {
        lock.withLock { stagedFormat }
    }

    func liveRouteMatches(preferredDeviceID: UInt32?, sampleRate: Double, channels: AVAudioChannelCount) -> Bool {
        let hook = lock.withLock { onLiveRouteMatches }
        hook?()
        return lock.withLock {
            if let override = liveMatchesOverride { return override }
            guard hasDevice else { return false }
            return abs(liveSampleRate - sampleRate) <= 1.0 && liveChannels == channels
        }
    }

    func installTap(format: AVAudioFormat, handler: @escaping (AVAudioPCMBuffer) -> Void) throws {
        lock.withLock {
            listenerGeneration &+= 1
            tapHandler = handler
        }
    }

    func start() throws {
        let hook = lock.withLock { onStartHook }
        hook?()
        try lock.withLock {
            startCount += 1
            if startFailuresRemaining > 0 {
                startFailuresRemaining -= 1
                throw MicStreamer.StartError.unavailable
            }
        }
    }

    func stop() {
        lock.withLock {
            stopCount += 1
            listenerGeneration &+= 1
        }
    }

    func removeTap() {
        lock.withLock {
            listenerGeneration &+= 1
            tapHandler = nil
        }
    }

    func currentToken() -> UInt64 {
        lock.withLock { listenerGeneration }
    }

    func fireGuardedRouteChange(token: UInt64? = nil) {
        let capturedToken = token ?? currentToken()
        let cb = lock.withLock { onGuardedConfigurationChange }
        cb?({ [weak self] in
            self?.lock.withLock { self?.listenerGeneration == capturedToken } ?? false
        })
    }
}

private func makeSolidBGRA(width: Int, height: Int, value: UInt32) throws -> CVPixelBuffer {
    var buffer: CVPixelBuffer?
    try #require(CVPixelBufferCreate(nil, width, height, kCVPixelFormatType_32BGRA, nil, &buffer) == kCVReturnSuccess)
    let pb = try #require(buffer)
    CVPixelBufferLockBaseAddress(pb, [])
    defer { CVPixelBufferUnlockBaseAddress(pb, []) }
    let base = try #require(CVPixelBufferGetBaseAddress(pb))
    let bpr = CVPixelBufferGetBytesPerRow(pb)
    for y in 0..<height {
        let row = base.advanced(by: y * bpr).assumingMemoryBound(to: UInt32.self)
        row.update(repeating: value, count: width)
    }
    return pb
}

private func makePatternBGRA(width: Int, height: Int, bg: UInt32, barColor: UInt32) throws -> CVPixelBuffer {
    var buffer: CVPixelBuffer?
    try #require(CVPixelBufferCreate(nil, width, height, kCVPixelFormatType_32BGRA, nil, &buffer) == kCVReturnSuccess)
    let pb = try #require(buffer)
    CVPixelBufferLockBaseAddress(pb, [])
    defer { CVPixelBufferUnlockBaseAddress(pb, []) }
    let base = try #require(CVPixelBufferGetBaseAddress(pb))
    let bpr = CVPixelBufferGetBytesPerRow(pb)
    for y in 0..<height {
        let row = base.advanced(by: y * bpr).assumingMemoryBound(to: UInt32.self)
        row.update(repeating: bg, count: width)
        if y >= height / 3 && y < (height * 2) / 3 {
            row.advanced(by: width / 4).update(repeating: barColor, count: width / 2)
        }
    }
    return pb
}

@Suite struct Wave4ClientHardeningTests {
    // MARK: - P0-1: MicStreamer retries survive listenerGeneration increment on attempt 0

    @Test func guardedRouteChangeRetriesRecoverAfterAttempt0InvalidatesListenerToken() throws {
        let backend = GenerationTrackingAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        mic.maxRouteChangeRetries = 4
        var scheduled: [(TimeInterval, DispatchWorkItem)] = []
        let schedLock = NSLock()
        mic.scheduleRecovery = { delay, work in
            schedLock.withLock { scheduled.append((delay, work)) }
        }
        var failures: [Error] = []
        mic.onFailure = { failures.append($0) }

        try mic.start()
        #expect(mic.running && mic.wantRunning)
        let tokenBefore = backend.currentToken()

        // Bluetooth HFP transition: attempt 0 sees 0 Hz, attempt 1 sees transient start error, attempt 2 succeeds at 16 kHz.
        backend.liveSampleRate = 16_000
        backend.zeroSampleRateAttemptsRemaining = 1
        backend.startFailuresRemaining = 1

        backend.fireGuardedRouteChange(token: tokenBefore)
        let attempt0 = try #require(schedLock.withLock { scheduled.popLast() })
        attempt0.1.perform()

        // Attempt 0 tore down the previous stream, advancing `listenerGeneration` so the old token is now stale.
        #expect(backend.currentToken() != tokenBefore)
        #expect(!mic.running && mic.wantRunning)
        #expect(failures.isEmpty)

        // Retry 1 MUST still run despite the invalidated initial listener token.
        let retry1 = try #require(schedLock.withLock { scheduled.popLast() })
        #expect(abs(retry1.0 - 0.2) < 0.001)
        retry1.1.perform()
        #expect(!mic.running && mic.wantRunning)
        #expect(failures.isEmpty)

        // Retry 2 MUST recover cleanly at 16 kHz.
        let retry2 = try #require(schedLock.withLock { scheduled.popLast() })
        #expect(abs(retry2.0 - 0.4) < 0.001)
        retry2.1.perform()
        #expect(mic.running && mic.wantRunning)
        #expect(backend.tapFormat().sampleRate == 16_000)
        #expect(failures.isEmpty)
        mic.stop()
    }

    @Test func guardedRouteChangeReportsTerminalFailureAfterExhaustingRetriesDespiteStaleInitialToken() throws {
        let backend = GenerationTrackingAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        mic.maxRouteChangeRetries = 3
        var scheduled: [DispatchWorkItem] = []
        let schedLock = NSLock()
        mic.scheduleRecovery = { _, work in
            schedLock.withLock { scheduled.append(work) }
        }
        var failures: [MicStreamer.StartError] = []
        mic.onFailure = { err in
            if let e = err as? MicStreamer.StartError { failures.append(e) }
        }

        try mic.start()
        let tokenBefore = backend.currentToken()
        backend.hasDevice = false
        backend.fireGuardedRouteChange(token: tokenBefore)

        // Execute attempt 0 + retries 1..3; old token becomes invalid on attempt 0, yet all 3 retries run and report onFailure.
        var executed = 0
        while let work = schedLock.withLock({ scheduled.isEmpty ? nil : scheduled.removeFirst() }) {
            work.perform()
            executed += 1
        }
        #expect(executed == 4)
        #expect(!mic.running && !mic.wantRunning)
        #expect(failures == [.noInputDevice])
        #expect(mic.lastFailure as? MicStreamer.StartError == .noInputDevice)
    }

    @Test func staleGuardedRouteChangeDoesNotCancelActivePendingRecovery() throws {
        let backend = GenerationTrackingAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        var scheduled: [DispatchWorkItem] = []
        let schedLock = NSLock()
        mic.scheduleRecovery = { _, work in
            schedLock.withLock { scheduled.append(work) }
        }

        try mic.start()
        let staleToken = backend.currentToken() - 1
        let liveToken = backend.currentToken()

        backend.liveSampleRate = 16_000
        backend.fireGuardedRouteChange(token: liveToken)
        let validWork = try #require(schedLock.withLock { scheduled.last })
        #expect(!validWork.isCancelled)

        // Late notification from a prior generation must not cancel the valid pending rebuild.
        backend.fireGuardedRouteChange(token: staleToken)
        #expect(!validWork.isCancelled)
        #expect(schedLock.withLock { scheduled.count == 1 })

        validWork.perform()
        #expect(mic.running && backend.tapFormat().sampleRate == 16_000)
        mic.stop()
    }

    // MARK: - P0-2 + P2: CoreAudioRenderContext OSAllocatedUnfairLock, instance queue key, mNumberBuffers reset & mData redirect

    @Test func renderContextResetsBufferCountAndReadsRedirectedMDataAcrossChannels() throws {
        let format = try #require(AVAudioFormat(standardFormatWithSampleRate: 24_000, channels: 2))
        let captureQueue = DispatchQueue(label: "test.wave4.render.redirect")
        let lock = NSLock()
        var leftSamples: [Float] = []
        var rightSamples: [Float] = []

        let context = CoreAudioRenderContext(
            unit: nil,
            format: format,
            maxFrames: 4096,
            captureQueue: captureQueue,
            handler: { pcm in
                guard let ch = pcm.floatChannelData else { return }
                let count = Int(pcm.frameLength)
                lock.withLock {
                    leftSamples.append(contentsOf: UnsafeBufferPointer(start: ch[0], count: count))
                    rightSamples.append(contentsOf: UnsafeBufferPointer(start: ch[1], count: count))
                }
            }
        )

        var flags = AudioUnitRenderActionFlags()
        var ts = AudioTimeStamp()

        // Call 1 corrupts mNumberBuffers and fails.
        let status1 = context.renderWith(ioActionFlags: &flags, inTimeStamp: &ts, inBusNumber: 1, inNumberFrames: 4) { _, _, _, _, abl in
            abl.pointee.mNumberBuffers = 0
            return kAudioUnitErr_CannotDoInCurrentContext
        }
        #expect(status1 == kAudioUnitErr_CannotDoInCurrentContext)

        // Call 2 must observe mNumberBuffers reset to 2 and copy samples from CoreAudio-redirected mData buffers.
        var externalLeft: [Float] = [0.125, 0.25, 0.375, 0.5]
        var externalRight: [Float] = [-0.5, -0.375, -0.25, -0.125]
        var sawBufferCount: UInt32 = 0
        let status2 = externalLeft.withUnsafeMutableBufferPointer { lBuf in
            externalRight.withUnsafeMutableBufferPointer { rBuf in
                context.renderWith(ioActionFlags: &flags, inTimeStamp: &ts, inBusNumber: 1, inNumberFrames: 4) { _, _, _, _, abl in
                    sawBufferCount = abl.pointee.mNumberBuffers
                    let list = UnsafeMutableAudioBufferListPointer(abl)
                    // Redirect mData away from scratchChannels to external buffers.
                    list[0].mData = UnsafeMutableRawPointer(lBuf.baseAddress!)
                    list[0].mDataByteSize = UInt32(4 * MemoryLayout<Float>.size)
                    list[1].mData = UnsafeMutableRawPointer(rBuf.baseAddress!)
                    list[1].mDataByteSize = UInt32(4 * MemoryLayout<Float>.size)
                    return noErr
                }
            }
        }
        #expect(status2 == noErr)
        #expect(sawBufferCount == 2)

        context.stopAndDrain()
        let (l, r) = lock.withLock { (leftSamples, rightSamples) }
        #expect(l == externalLeft)
        #expect(r == externalRight)
    }

    @Test func renderContextUsesInstanceScopedCaptureQueueKey() throws {
        let format = try #require(AVAudioFormat(standardFormatWithSampleRate: 24_000, channels: 1))
        let queueA = DispatchQueue(label: "test.wave4.capture.queueA")
        let queueB = DispatchQueue(label: "test.wave4.capture.queueB")
        let keyB = DispatchSpecificKey<UInt8>()
        queueB.setSpecific(key: keyB, value: 9)

        let lock = NSLock()
        var ranOnQueueB = false
        var delivered = 0

        let ctxA = CoreAudioRenderContext(unit: nil, format: format, maxFrames: 4096, captureQueue: queueA, handler: { _ in })
        let ctxB = CoreAudioRenderContext(unit: nil, format: format, maxFrames: 4096, captureQueue: queueB, handler: { _ in
            let onB = DispatchQueue.getSpecific(key: keyB) == 9
            lock.withLock {
                ranOnQueueB = onB
                delivered += 1
            }
        })

        let samples = [Float](repeating: 0.2, count: 64)
        samples.withUnsafeBufferPointer { buf in
            _ = ctxB.enqueue(channels: [UnsafeMutablePointer(mutating: buf.baseAddress!)], frames: 64)
        }

        // Calling ctxB.stopAndDrain() from ctxA's capture queue must hop to queueB, never run inline on queueA.
        queueA.sync {
            ctxB.stopAndDrain()
        }
        ctxA.stopAndDrain()

        let (count, onB) = lock.withLock { (delivered, ranOnQueueB) }
        #expect(count == 1)
        #expect(onB)
    }

    // MARK: - P0-3 + P2: Capture small-surface Skydive cruise <-> inspect alternation & heartbeat lumaGrid check

    @Test(arguments: [
        DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 600, heightPt: 450, scale: 2),
        DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1280, heightPt: 800, scale: 1),
    ])
    func skydiveSmallSurfaceAlternatesCruiseAndInspectWithoutDropsOrFreeze(area: DisplayGeometry) throws {
        var frames: [CapturedFrame] = []
        var opts = CaptureOptions()
        opts.maxEdge = 1280
        opts.emitTileGrid = false
        let capture = ScreenCapturer(options: opts, clock: SessionClock()) { frames.append($0) }
        defer { capture.stop() }
        capture.display = area
        capture.fullDisplay = area
        capture.secureFields = { _ in .mask([]) }
        capture.updateStreamConfiguration = { _, done in done(nil) }
        capture.setSkydiveSampling(true)
        capture.queue.sync {}

        #expect(capture.canChangeScale(for: area))
        let cruiseCfg = capture.configuration(for: area, skydive: true, maxEdge: nil)
        let inspectCfg = capture.configuration(for: area, skydive: true, maxEdge: 2048)
        #expect((cruiseCfg.width, cruiseCfg.height) != (inspectCfg.width, inspectCfg.height))

        let cruiseA = try makePatternBGRA(width: cruiseCfg.width, height: cruiseCfg.height, bg: 0xFFEEEEEE, barColor: 0xFF222222)
        let inspectA = try makePatternBGRA(width: inspectCfg.width, height: inspectCfg.height, bg: 0xFFEEEEEE, barColor: 0xFF222222)
        let cruiseB = try makePatternBGRA(width: cruiseCfg.width, height: cruiseCfg.height, bg: 0xFF202020, barColor: 0xFFE0E0E0)
        let inspectB = try makePatternBGRA(width: inspectCfg.width, height: inspectCfg.height, bg: 0xFF202020, barColor: 0xFFE0E0E0)

        // 1) Cruise -> Inspect -> Cruise (static, then changed)
        capture.queue.sync {
            capture.now = { 0.0 }
            capture.process(cruiseA, status: .complete, displayTime: nil, captured: 0.0)
            capture.now = { 0.1 }
            capture.process(inspectA, status: .complete, displayTime: nil, captured: 0.1, fromSnapshot: true, maxEdge: 2048)
            capture.now = { 0.4 }
            capture.process(cruiseA, status: .complete, displayTime: nil, captured: 0.4)
            capture.now = { 0.8 }
            capture.process(cruiseB, status: .complete, displayTime: nil, captured: 0.8)
            capture.now = { 0.9 }
            capture.process(inspectB, status: .complete, displayTime: nil, captured: 0.9, fromSnapshot: true, maxEdge: 2048)
            capture.now = { 1.3 }
            capture.process(cruiseA, status: .complete, displayTime: nil, captured: 1.3)
        }

        try #require(frames.count == 5)
        #expect((frames[0].width, frames[0].height) == (cruiseCfg.width, cruiseCfg.height))
        #expect(frames[0].lumaGrid?.filtered != nil)
        #expect((frames[1].width, frames[1].height) == (inspectCfg.width, inspectCfg.height))
        #expect(frames[1].lumaGrid?.filtered != nil)
        #expect((frames[2].width, frames[2].height) == (cruiseCfg.width, cruiseCfg.height))
        #expect((frames[3].width, frames[3].height) == (inspectCfg.width, inspectCfg.height))
        #expect((frames[4].width, frames[4].height) == (cruiseCfg.width, cruiseCfg.height))
        #expect(!capture.queue.sync { capture.awaitingCruise })
    }

    @Test(arguments: [
        DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 600, heightPt: 450, scale: 2),
        DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1280, heightPt: 800, scale: 1),
    ])
    func skydiveInspectFirstNeverFreezesSubsequentCruiseFrames(area: DisplayGeometry) throws {
        var frames: [CapturedFrame] = []
        var opts = CaptureOptions()
        opts.maxEdge = 1280
        opts.emitTileGrid = false
        let capture = ScreenCapturer(options: opts, clock: SessionClock()) { frames.append($0) }
        defer { capture.stop() }
        capture.display = area
        capture.fullDisplay = area
        capture.secureFields = { _ in .mask([]) }
        capture.updateStreamConfiguration = { _, done in done(nil) }
        capture.setSkydiveSampling(true)
        capture.queue.sync {}

        let cruiseCfg = capture.configuration(for: area, skydive: true, maxEdge: nil)
        let inspectCfg = capture.configuration(for: area, skydive: true, maxEdge: 2048)
        let inspectPB = try makeSolidBGRA(width: inspectCfg.width, height: inspectCfg.height, value: 0xFFDDDDDD)
        let cruisePB = try makeSolidBGRA(width: cruiseCfg.width, height: cruiseCfg.height, value: 0xFFDDDDDD)
        let cruiseNext = try makeSolidBGRA(width: cruiseCfg.width, height: cruiseCfg.height, value: 0xFF333333)

        // Inspect arrives FIRST (sets awaitingCruise = true); cruise frames MUST NOT freeze.
        capture.queue.sync {
            capture.now = { 0.0 }
            capture.process(inspectPB, status: .complete, displayTime: nil, captured: 0.0, fromSnapshot: true, maxEdge: 2048)
            #expect(capture.awaitingCruise)
            capture.now = { 0.4 }
            capture.process(cruisePB, status: .complete, displayTime: nil, captured: 0.4)
            #expect(!capture.awaitingCruise)
            capture.now = { 0.8 }
            capture.process(cruiseNext, status: .complete, displayTime: nil, captured: 0.8)
        }

        try #require(frames.count == 3)
        #expect((frames[0].width, frames[0].height) == (inspectCfg.width, inspectCfg.height))
        #expect((frames[1].width, frames[1].height) == (cruiseCfg.width, cruiseCfg.height))
        #expect((frames[2].width, frames[2].height) == (cruiseCfg.width, cruiseCfg.height))
    }

    @Test func missingPreviousFilteredGridFallsBackToChangedAndClearsAwaitingCruise() throws {
        let area = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 600, heightPt: 450, scale: 2)
        var frames: [CapturedFrame] = []
        var opts = CaptureOptions()
        opts.maxEdge = 1280
        opts.emitTileGrid = false
        let capture = ScreenCapturer(options: opts, clock: SessionClock()) { frames.append($0) }
        defer { capture.stop() }
        capture.display = area
        capture.fullDisplay = area
        capture.secureFields = { _ in .mask([]) }
        capture.updateStreamConfiguration = { _, done in done(nil) }
        capture.setSkydiveSampling(true)
        capture.queue.sync {}

        let cruiseCfg = capture.configuration(for: area, skydive: true, maxEdge: nil)
        let inspectCfg = capture.configuration(for: area, skydive: true, maxEdge: 2048)
        let cruisePB = try makeSolidBGRA(width: cruiseCfg.width, height: cruiseCfg.height, value: 0xFF999999)

        // Seed a mismatched `lastSurfaceGrid` with `filtered == nil` and `awaitingCruise == true`.
        let fakeSamples = [UInt8](repeating: 150, count: FrameGate.cols * FrameGate.rows * 3)
        capture.queue.sync {
            capture.lastSurfaceGrid = FrameLumaGrid(
                cols: FrameGate.cols,
                rows: FrameGate.rows,
                width: inspectCfg.width,
                height: inspectCfg.height,
                samples: fakeSamples,
                filtered: nil
            )
            capture.awaitingCruise = true
            capture.now = { 1.0 }
            capture.process(cruisePB, status: .complete, displayTime: nil, captured: 1.0)
        }

        try #require(frames.count == 1)
        #expect(frames[0].width == cruiseCfg.width && frames[0].height == cruiseCfg.height)
        #expect(frames[0].changedRect == [0, 0, cruiseCfg.width, cruiseCfg.height])
        #expect(!capture.queue.sync { capture.awaitingCruise })
        #expect(capture.queue.sync { capture.lastSurfaceGrid?.filtered != nil })
    }

    @Test func heartbeatIfDueValidatesLastSurfaceGridDimensions() throws {
        let area = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 600, heightPt: 450, scale: 2)
        var frames: [CapturedFrame] = []
        var opts = CaptureOptions()
        opts.heartbeat = 1.0
        opts.emitTileGrid = false
        let capture = ScreenCapturer(options: opts, clock: SessionClock()) { frames.append($0) }
        defer { capture.stop() }
        capture.display = area
        capture.fullDisplay = area
        capture.secureFields = { _ in .mask([]) }

        let cruisePB = try makeSolidBGRA(width: 1024, height: 768, value: 0xFF888888)
        let samples = [UInt8](repeating: 136, count: FrameGate.cols * FrameGate.rows * 3)
        let wrongGrid = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows, width: 1200, height: 900, samples: samples)
        let rightGrid = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows, width: 1024, height: 768, samples: samples)

        capture.queue.sync {
            capture.lastSent = 0.0
            capture.lastSurfaceGrid = wrongGrid
            capture.now = { 2.0 }
            capture.heartbeatIfDue(cruisePB, area: area, captured: 2.0)

            capture.lastSurfaceGrid = rightGrid
            capture.now = { 4.0 }
            capture.heartbeatIfDue(cruisePB, area: area, captured: 4.0)
        }

        try #require(frames.count == 2)
        #expect(frames[0].lumaGrid == nil)
        #expect(frames[1].lumaGrid == rightGrid)
    }

    // MARK: - P0-4: HAL block listener hot-unplug / delayed callback safety

    @Test func halBlockListenerLateInvocationAfterRemovalAndDeallocIsSafe() {
        var capturedBlock: AudioObjectPropertyListenerBlock?
        var notified = 0
        weak var weakBackend: CoreAudioInputBackend?
        let queue = DispatchQueue(label: "test.wave4.hal.uaf")

        autoreleasepool {
            let backend = CoreAudioInputBackend(
                inputChannels: { _ in 1 },
                defaultDeviceID: { 49 },
                isDeviceAlive: { _ in true },
                nominalSampleRate: { _ in 48_000 },
                addPropertyListener: { _, _, _, block in
                    capturedBlock = block
                    return (noErr, NSObject())
                },
                removePropertyListener: { _, _, _, _ in
                    // Simulate device hot-unplug returning BadDevice while a callback is still in flight.
                    return kAudioHardwareBadDeviceError
                },
                listenerQueue: queue
            )
            weakBackend = backend
            backend.onConfigurationChange = { notified += 1 }
            let addr = AudioObjectPropertyAddress(
                mSelector: kAudioDevicePropertyNominalSampleRate,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            #expect(backend.registerHALListener(objectID: 49, address: addr, change: .sampleRateChanged, token: 0))
            backend.removeRouteListeners()

            // Invoke the in-flight block after removal (while backend is still alive).
            var dummyAddr = addr
            capturedBlock?(1, &dummyAddr)
            queue.sync {}
        }

        // Backend must have deallocated despite holding `capturedBlock`, and invoking it post-dealloc must not crash.
        #expect(weakBackend == nil)
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyNominalSampleRate,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        capturedBlock?(1, &addr)
        queue.sync {}
        #expect(notified == 0)
    }

    // MARK: - P1-5: liveRouteMatches detects real hardware changes & prevents quiet-window swallowing

    @Test func coreAudioBackendLiveRouteMatchesQueriesLiveHardware() {
        var channels: [UInt32: Int] = [49: 1, 88: 1]
        var alive: [UInt32: Bool] = [49: true, 88: true]
        var rates: [UInt32: Double] = [49: 16_000, 88: 16_000]
        var defaultDev: UInt32? = 49

        let backend = CoreAudioInputBackend(
            inputChannels: { channels[$0] ?? 0 },
            defaultDeviceID: { defaultDev },
            isDeviceAlive: { alive[$0] ?? false },
            nominalSampleRate: { rates[$0] },
            addPropertyListener: { _, _, _, _ in (noErr, NSObject()) },
            removePropertyListener: { _, _, _, _ in noErr }
        )
        backend.installRouteListeners(deviceID: 49, followingDefault: true, sampleRate: 16_000, inputChannels: 1)

        // Exact match on live hardware
        #expect(backend.liveRouteMatches(preferredDeviceID: nil, sampleRate: 16_000, channels: 1))

        // Live sample rate shift (16 kHz -> 24 kHz) detected even without touching staged
        rates[49] = 24_000
        #expect(!backend.liveRouteMatches(preferredDeviceID: nil, sampleRate: 16_000, channels: 1))
        rates[49] = 16_000

        // System default switches to another 16 kHz mono device (49 -> 88): detected!
        defaultDev = 88
        #expect(!backend.liveRouteMatches(preferredDeviceID: nil, sampleRate: 16_000, channels: 1))
        defaultDev = 49

        // Channel configuration change (1 -> 2): detected!
        channels[49] = 2
        #expect(!backend.liveRouteMatches(preferredDeviceID: nil, sampleRate: 16_000, channels: 1))
        channels[49] = 1

        // Device dies: detected!
        alive[49] = false
        #expect(!backend.liveRouteMatches(preferredDeviceID: nil, sampleRate: 16_000, channels: 1))
        alive[49] = true

        // Switching from following default (nil) to explicit device 49: followingDefault differs -> detected!
        #expect(!backend.liveRouteMatches(preferredDeviceID: 49, sampleRate: 16_000, channels: 1))

        backend.removeRouteListeners()
        #expect(!backend.liveRouteMatches(preferredDeviceID: nil, sampleRate: 16_000, channels: 1))
    }

    @Test func micStreamerDetectsSecondSwitchInsideQuietWindowAndHadPendingDespiteFrozenTapFormat() throws {
        let backend = GenerationTrackingAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        var now: TimeInterval = 10.0
        mic.clockNow = { now }
        mic.selfNotificationQuietWindow = 0.25

        var scheduled: [DispatchWorkItem] = []
        let schedLock = NSLock()
        mic.scheduleRecovery = { _, work in
            schedLock.withLock { scheduled.append(work) }
        }

        try mic.start()

        // Rebuild to 16 kHz.
        backend.liveSampleRate = 16_000
        now = 11.0
        mic.handleConfigurationChange()
        #expect(mic.running && backend.tapFormat().sampleRate == 16_000)

        // 50ms later (inside 250ms quiet window): live hardware matches -> suppressed.
        now = 11.05
        backend.onConfigurationChange?()
        #expect(schedLock.withLock { scheduled.isEmpty })

        // 100ms later (STILL inside 250ms quiet window): AirPods switch 16 kHz -> 24 kHz while frozen tapFormat() stays 16 kHz!
        now = 11.10
        backend.liveSampleRate = 24_000
        #expect(backend.tapFormat().sampleRate == 16_000)
        backend.onConfigurationChange?()
        #expect(schedLock.withLock { scheduled.count == 1 })

        // Execute rebuild to 24 kHz, simulating another live change arriving mid-rebuild (`hadPending`) while tapFormat() stays frozen at 24 kHz.
        let work = try #require(schedLock.withLock { scheduled.popLast() })
        var injectedMidRebuild = false
        backend.onSelectDevice = { [weak backend] in
            guard !injectedMidRebuild else { return }
            injectedMidRebuild = true
            // Mid-rebuild live switch to 48 kHz + notification while `isRebuilding == true`.
            backend?.liveSampleRate = 48_000
            backend?.onConfigurationChange?()
        }
        work.perform()

        // `hadPending` queried `liveRouteMatches`, detected 48 kHz != 24 kHz despite frozen `tapFormat()`, and queued a follow-up rebuild!
        let followUp = try #require(schedLock.withLock { scheduled.popLast() })
        followUp.perform()
        #expect(mic.running && backend.tapFormat().sampleRate == 48_000)
        mic.stop()
    }

    // MARK: - P1-6 & P1-7: Protected callbacks + Render-failure self-healing with cooldown

    @Test func handleRenderFailureTriggersSelfHealingOncePerCooldownAndFailsWhenExhaustedOrNoDevice() {
        var channels: [UInt32: Int] = [49: 1]
        var now: TimeInterval = 100.0
        let queue = DispatchQueue(label: "test.wave4.render.heal")

        let backend = CoreAudioInputBackend(
            inputChannels: { channels[$0] ?? 0 },
            defaultDeviceID: { channels[49, default: 0] > 0 ? 49 : nil },
            isDeviceAlive: { channels[$0, default: 0] > 0 },
            nominalSampleRate: { _ in 48_000 },
            addPropertyListener: { _, _, _, _ in (noErr, NSObject()) },
            removePropertyListener: { _, _, _, _ in noErr },
            listenerQueue: queue
        )
        backend.renderFailureRecoveryCooldown = 10.0
        backend.clockNow = { now }

        let lock = NSLock()
        var recoveryCalls = 0
        var runtimeFailures: [MicStreamer.StartError] = []
        backend.onGuardedConfigurationChange = { isValid in
            #expect(isValid())
            lock.withLock { recoveryCalls += 1 }
        }
        backend.onRuntimeFailure = { err, isValid in
            #expect(isValid())
            if let e = err as? MicStreamer.StartError {
                lock.withLock { runtimeFailures.append(e) }
            }
        }

        // 1) First persistent render failure while device is present -> self-heals instead of killing Live!
        backend.installRouteListeners(deviceID: 49, followingDefault: true, sampleRate: 48_000, inputChannels: 1)
        backend.handleRenderFailure(status: kAudioUnitErr_CannotDoInCurrentContext, token: 0)
        queue.sync {}
        #expect(lock.withLock { recoveryCalls == 1 && runtimeFailures.isEmpty })
        // Render failure also marks liveRouteMatches false so quiet window cannot swallow the rebuild.
        #expect(!backend.liveRouteMatches(preferredDeviceID: nil, sampleRate: 48_000, channels: 1))

        // Simulate rebuild completing (new token = 1) and failing render again 0.2s later (inside 10s cooldown).
        backend.removeRouteListeners()
        backend.installRouteListeners(deviceID: 49, followingDefault: true, sampleRate: 48_000, inputChannels: 1)
        now = 100.2
        backend.handleRenderFailure(status: kAudioUnitErr_CannotDoInCurrentContext, token: 1)
        queue.sync {}
        #expect(lock.withLock { recoveryCalls == 1 && runtimeFailures == [.unavailable] })

        // 2) After cooldown elapses, a healthy session can self-heal on render failure again.
        backend.removeRouteListeners()
        backend.installRouteListeners(deviceID: 49, followingDefault: true, sampleRate: 48_000, inputChannels: 1)
        now = 111.0
        backend.handleRenderFailure(status: kAudioUnitErr_CannotDoInCurrentContext, token: 2)
        queue.sync {}
        #expect(lock.withLock { recoveryCalls == 2 && runtimeFailures == [.unavailable] })

        // 3) When no input device remains, immediately reports terminal `.noInputDevice` even outside cooldown.
        backend.removeRouteListeners()
        backend.installRouteListeners(deviceID: 49, followingDefault: true, sampleRate: 48_000, inputChannels: 1)
        channels[49] = 0
        now = 130.0
        backend.handleRenderFailure(status: kAudioUnitErr_CannotDoInCurrentContext, token: 3)
        queue.sync {}
        #expect(lock.withLock { recoveryCalls == 2 && runtimeFailures == [.unavailable, .noInputDevice] })
        backend.removeRouteListeners()
    }

    @Test func coreAudioBackendCallbackAccessIsThreadSafeUnderConcurrentUpdates() {
        let queue = DispatchQueue(label: "test.wave4.callback.race")
        let backend = CoreAudioInputBackend(
            inputChannels: { _ in 1 },
            defaultDeviceID: { 49 },
            isDeviceAlive: { _ in true },
            nominalSampleRate: { _ in 48_000 },
            addPropertyListener: { _, _, _, _ in (noErr, NSObject()) },
            removePropertyListener: { _, _, _, _ in noErr },
            listenerQueue: queue
        )
        backend.installRouteListeners(deviceID: 49, followingDefault: true, sampleRate: 48_000, inputChannels: 1)

        let group = DispatchGroup()
        group.enter()
        DispatchQueue.global(qos: .userInitiated).async {
            for _ in 0..<50 {
                backend.onConfigurationChange = {}
                backend.onGuardedConfigurationChange = { _ in }
                backend.onRuntimeFailure = { _, _ in }
                backend.onConfigurationChange = nil
                backend.onGuardedConfigurationChange = nil
                backend.onRuntimeFailure = nil
            }
            group.leave()
        }
        for _ in 0..<25 {
            backend.handleRenderFailure(status: kAudioUnitErr_CannotDoInCurrentContext, token: 0)
        }
        group.wait()
        queue.sync {}
        backend.removeRouteListeners()
    }

    // MARK: - P2: installRouteListeners detects immediate live HAL drift during AudioOutputUnitStart

    @Test func installRouteListenersDetectsImmediateHALDriftAndTriggersRebuild() {
        let queue = DispatchQueue(label: "test.wave4.hal.drift")
        let triggered = DispatchSemaphore(value: 0)
        var guardValid = false

        // Device switched to 16 kHz HFP during AudioOutputUnitStart before listeners finished installing.
        let backend = CoreAudioInputBackend(
            inputChannels: { _ in 1 },
            defaultDeviceID: { 49 },
            isDeviceAlive: { _ in true },
            nominalSampleRate: { _ in 16_000 },
            addPropertyListener: { _, _, _, _ in (noErr, NSObject()) },
            removePropertyListener: { _, _, _, _ in noErr },
            listenerQueue: queue
        )
        backend.onGuardedConfigurationChange = { isValid in
            guardValid = isValid()
            triggered.signal()
        }

        // Snapshot bound at 48 kHz, while live HAL already reports 16 kHz -> immediate drift check must fire!
        backend.installRouteListeners(deviceID: 49, followingDefault: true, sampleRate: 48_000, inputChannels: 1)
        #expect(triggered.wait(timeout: .now() + 2.0) == .success)
        #expect(guardValid)
        backend.removeRouteListeners()
    }

    // MARK: - Review Blocking 1: Early route change / render failure during MicStreamer.start() triggers follow-up rebuild

    @Test func earlyRouteChangeDuringBackendStartSchedulesFollowUpRebuild() throws {
        let backend = GenerationTrackingAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        var scheduled: [DispatchWorkItem] = []
        let schedLock = NSLock()
        mic.scheduleRecovery = { _, work in
            schedLock.withLock { scheduled.append(work) }
        }

        // 1) Synchronous early drift / early render failure during `backend.start()` before `_wantRunning = true`.
        var firedSync = false
        backend.onStartHook = { [weak backend] in
            guard !firedSync, let backend else { return }
            firedSync = true
            backend.liveSampleRate = 16_000
            backend.fireGuardedRouteChange()
        }

        try mic.start()
        #expect(mic.running && mic.wantRunning)
        let syncFollowUp = try #require(schedLock.withLock { scheduled.popLast() })
        backend.onStartHook = nil
        syncFollowUp.perform()
        #expect(mic.running && backend.tapFormat().sampleRate == 16_000)
        mic.stop()

        // 2) Asynchronous early render failure arriving on another thread while `backend.start()` is in progress.
        backend.liveSampleRate = 48_000
        let enteredStart = DispatchSemaphore(value: 0)
        let asyncFired = DispatchSemaphore(value: 0)
        backend.onStartHook = { [weak backend] in
            enteredStart.signal()
            _ = asyncFired.wait(timeout: .now() + 2.0)
            _ = backend
        }
        let startDone = DispatchSemaphore(value: 0)
        var startError: Error?
        DispatchQueue.global(qos: .userInitiated).async {
            do { try mic.start() } catch { startError = error }
            startDone.signal()
        }
        #expect(enteredStart.wait(timeout: .now() + 2.0) == .success)
        backend.liveMatchesOverride = false // simulates `routeSnapshot?.renderFailed = true`
        backend.fireGuardedRouteChange()
        asyncFired.signal()
        #expect(startDone.wait(timeout: .now() + 2.0) == .success)
        #expect(startError == nil && mic.running && mic.wantRunning)
        let asyncFollowUp = try #require(schedLock.withLock { scheduled.popLast() })
        backend.onStartHook = nil
        backend.liveMatchesOverride = nil
        backend.liveSampleRate = 24_000
        asyncFollowUp.perform()
        #expect(mic.running && backend.tapFormat().sampleRate == 24_000)
        mic.stop()

        // 3) Benign self-notification during `backend.start()` when live route still matches does NOT schedule follow-up.
        backend.onStartHook = { [weak backend] in
            backend?.fireGuardedRouteChange()
        }
        try mic.start()
        #expect(schedLock.withLock { scheduled.isEmpty })
        mic.stop()

        // 4) Failed `backend.start()` clears `isStarting` and `pendingConfigChange` cleanly.
        backend.startFailuresRemaining = 1
        backend.onStartHook = { [weak backend] in
            backend?.liveSampleRate = 16_000
            backend?.fireGuardedRouteChange()
        }
        #expect(throws: MicStreamer.StartError.unavailable) {
            try mic.start()
        }
        #expect(!mic.running && !mic.wantRunning)
        #expect(schedLock.withLock { scheduled.isEmpty })
        backend.onStartHook = nil
        try mic.start()
        #expect(mic.running && schedLock.withLock { scheduled.isEmpty })
        mic.stop()
    }

    // MARK: - Review Blocking 2: Quiet-window TOCTOU race never cancels a newer stream's valid recovery

    @Test func staleQuietWindowCallbackSupersededDuringLiveRouteCheckNeverCancelsNewStreamRecovery() throws {
        let backend = GenerationTrackingAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        var now: TimeInterval = 50.0
        mic.clockNow = { now }
        mic.selfNotificationQuietWindow = 0.25

        var scheduled: [DispatchWorkItem] = []
        let schedLock = NSLock()
        mic.scheduleRecovery = { _, work in
            schedLock.withLock { scheduled.append(work) }
        }

        // Start Run A and rebuild to 16 kHz so Run A is inside its quiet window.
        try mic.start()
        backend.liveSampleRate = 16_000
        now = 51.0
        mic.handleConfigurationChange()
        let tokenA = backend.currentToken()

        // Pause Run A's callback inside `liveRouteMatches` (outside `state.lock`).
        let enteredLiveCheck = DispatchSemaphore(value: 0)
        let releaseLiveCheck = DispatchSemaphore(value: 0)
        var hookOnce = true
        backend.onLiveRouteMatches = {
            guard hookOnce else { return }
            hookOnce = false
            enteredLiveCheck.signal()
            _ = releaseLiveCheck.wait(timeout: .now() + 2.0)
        }

        now = 51.05 // inside 250ms quiet window
        backend.liveSampleRate = 24_000 // so Run A's liveRouteMatches will return false
        let callbackADone = DispatchSemaphore(value: 0)
        DispatchQueue.global(qos: .userInitiated).async {
            backend.fireGuardedRouteChange(token: tokenA)
            callbackADone.signal()
        }
        #expect(enteredLiveCheck.wait(timeout: .now() + 2.0) == .success)

        // While Callback A is suspended in `liveRouteMatches`, stop Run A, start Run B,
        // and schedule a valid recovery work item on Run B.
        backend.onLiveRouteMatches = nil
        mic.stop()
        try mic.start()
        let tokenB = backend.currentToken()
        #expect(tokenB != tokenA)
        backend.liveSampleRate = 48_000
        backend.fireGuardedRouteChange(token: tokenB)
        let validWorkB = try #require(schedLock.withLock { scheduled.last })
        #expect(!validWorkB.isCancelled)
        let countBefore = schedLock.withLock { scheduled.count }

        // Release stale Callback A: its second `state.withLock` must re-verify `ifValid()` and `initialGen`
        // and MUST NOT cancel `validWorkB` or schedule a stale rebuild.
        releaseLiveCheck.signal()
        #expect(callbackADone.wait(timeout: .now() + 2.0) == .success)
        #expect(!validWorkB.isCancelled)
        #expect(schedLock.withLock { scheduled.count == countBefore })

        validWorkB.perform()
        #expect(mic.running && backend.tapFormat().sampleRate == 48_000)
        mic.stop()
    }

    @Test func supersededQuietWindowCallbackOnSameStreamNeverCancelsNewerRecoveryWork() throws {
        let backend = GenerationTrackingAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        var now: TimeInterval = 70.0
        mic.clockNow = { now }
        mic.selfNotificationQuietWindow = 0.25

        var scheduled: [DispatchWorkItem] = []
        let schedLock = NSLock()
        mic.scheduleRecovery = { _, work in
            schedLock.withLock { scheduled.append(work) }
        }

        try mic.start()
        backend.liveSampleRate = 16_000
        now = 71.0
        mic.handleConfigurationChange()
        let token = backend.currentToken()

        let enteredLiveCheck = DispatchSemaphore(value: 0)
        let releaseLiveCheck = DispatchSemaphore(value: 0)
        var hookOnce = true
        backend.onLiveRouteMatches = {
            guard hookOnce else { return }
            hookOnce = false
            enteredLiveCheck.signal()
            _ = releaseLiveCheck.wait(timeout: .now() + 2.0)
        }

        now = 71.05
        backend.liveSampleRate = 24_000
        let firstDone = DispatchSemaphore(value: 0)
        DispatchQueue.global(qos: .userInitiated).async {
            backend.fireGuardedRouteChange(token: token)
            firstDone.signal()
        }
        #expect(enteredLiveCheck.wait(timeout: .now() + 2.0) == .success)

        // While first callback is inside `liveRouteMatches`, quiet window expires and a newer
        // callback on the SAME stream advances `routeChangeGeneration` and schedules `newerWork`.
        backend.onLiveRouteMatches = nil
        now = 72.0
        backend.fireGuardedRouteChange(token: token)
        let newerWork = try #require(schedLock.withLock { scheduled.last })
        #expect(!newerWork.isCancelled)
        let countBefore = schedLock.withLock { scheduled.count }

        releaseLiveCheck.signal()
        #expect(firstDone.wait(timeout: .now() + 2.0) == .success)
        #expect(!newerWork.isCancelled)
        #expect(schedLock.withLock { scheduled.count == countBefore })

        newerWork.perform()
        #expect(mic.running && backend.tapFormat().sampleRate == 24_000)
        mic.stop()
    }
}
