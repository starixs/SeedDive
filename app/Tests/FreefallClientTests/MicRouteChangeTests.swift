import AudioToolbox
import AVFoundation
import Testing
@testable import FreefallClient

private final class FakeAudioBackend: AudioInputBackend {
    var permission: AVAuthorizationStatus = .authorized
    var hasDevice = true
    var currentFormat: AVAudioFormat
    var lastSelectionError: Error?
    var selectedDevices: [UInt32?] = []
    var startCount = 0
    var stopCount = 0
    var removeTapCount = 0
    var startError: Error?
    var onStop: (() -> Void)?
    var onDiscardPendingCapture: (() -> Void)?
    var tapHandler: ((AVAudioPCMBuffer) -> Void)?
    var onConfigurationChange: (() -> Void)?
    var onGuardedConfigurationChange: ((@escaping () -> Bool) -> Void)?
    var onRuntimeFailure: ((Error, @escaping () -> Bool) -> Void)?

    init(rate: Double = 48_000) {
        self.currentFormat = AVAudioFormat(standardFormatWithSampleRate: rate, channels: 1)!
    }

    func requestAccess() {}
    func hasInputDevice(_ deviceID: UInt32?) -> Bool { hasDevice }
    func selectDevice(_ deviceID: UInt32?) { selectedDevices.append(deviceID) }
    func tapFormat() -> AVAudioFormat { currentFormat }
    func installTap(format: AVAudioFormat, handler: @escaping (AVAudioPCMBuffer) -> Void) throws {
        tapHandler = handler
    }
    func start() throws {
        startCount += 1
        if let startError { throw startError }
    }
    func stop() {
        stopCount += 1
        onStop?()
    }
    func removeTap() { removeTapCount += 1; tapHandler = nil }
    func discardPendingCapture() { onDiscardPendingCapture?() }
}

private func toneBuffer(format: AVAudioFormat, seconds: Double = 0.1) throws -> AVAudioPCMBuffer {
    let frames = AVAudioFrameCount(format.sampleRate * seconds)
    let buf = try #require(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames))
    buf.frameLength = frames
    let data = try #require(buf.floatChannelData)
    for i in 0..<Int(frames) {
        data[0][i] = 0.25 * sin(2 * .pi * 440 * Float(i) / Float(format.sampleRate))
    }
    return buf
}

@Suite struct MicRouteChangeTests {
    @Test func routeChangeRebuildsTapForNewSampleRateAndKeepsStreaming() throws {
        let backend = FakeAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        var chunks: [Data] = []
        let lock = NSLock()
        mic.onChunk = { data in lock.withLock { chunks.append(data) } }

        try mic.start()
        #expect(mic.running && backend.startCount == 1)

        // Emit PCM at 48 kHz (built-in mic)
        backend.tapHandler?(try toneBuffer(format: backend.currentFormat))
        mic.discardPendingAudio()

        // Simulate Bluetooth AirPods HFP switch to 16 kHz -> AVAudioEngineConfigurationChange
        backend.currentFormat = AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1)!
        mic.handleConfigurationChange()

        #expect(mic.running)
        #expect(backend.stopCount == 1)
        #expect(backend.removeTapCount == 1)
        #expect(backend.startCount == 2)
        #expect(backend.selectedDevices.count == 2)

        // Emit PCM at the new 16 kHz rate -> converted cleanly to 24 kHz chunks
        let before = lock.withLock { chunks.count }
        backend.tapHandler?(try toneBuffer(format: backend.currentFormat))
        mic.stop()
        let after = lock.withLock { chunks.count }
        #expect(after > before)
    }

    @Test func routeChangeWhileStoppedIsANoOp() {
        let backend = FakeAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        mic.handleConfigurationChange()
        #expect(!mic.running && backend.startCount == 0 && backend.stopCount == 0)
    }

    @Test func routeChangeWithNoRemainingInputDeviceStopsCleanlyWithoutCrashing() throws {
        let backend = FakeAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        mic.maxRouteChangeRetries = 0
        var failures: [MicStreamer.StartError] = []
        mic.onFailure = { error in
            if let startError = error as? MicStreamer.StartError {
                failures.append(startError)
            }
            mic.stop()
        }
        try mic.start()
        #expect(mic.running)

        backend.hasDevice = false
        mic.handleConfigurationChange()
        #expect(!mic.running)
        #expect(backend.stopCount == 1 && backend.removeTapCount == 1 && backend.startCount == 1)
        #expect(failures == [.noInputDevice])
    }

    @Test func routeChangeRestartFailureNotifiesOwnerAndStopsCleanly() throws {
        let backend = FakeAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        mic.maxRouteChangeRetries = 0
        var failures: [MicStreamer.StartError] = []
        mic.onFailure = { error in
            if let startError = error as? MicStreamer.StartError {
                failures.append(startError)
            }
            mic.stop()
        }
        try mic.start()
        #expect(mic.running)

        backend.startError = MicStreamer.StartError.unavailable
        mic.handleConfigurationChange()
        #expect(!mic.running)
        #expect(failures == [.unavailable])
    }

    @Test func staleRouteChangeAndFailureCallbackNeverHitNextRecording() throws {
        let backend = FakeAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        mic.maxRouteChangeRetries = 0
        var failureA: [MicStreamer.StartError] = []
        var failureB: [MicStreamer.StartError] = []

        mic.onFailure = { err in
            if let e = err as? MicStreamer.StartError { failureA.append(e) }
        }
        try mic.start()
        // Swap onFailure to B's callback during stop() to simulate a race where
        // Run B registers its callback before Run A delivers its failure.
        backend.onStop = {
            mic.onFailure = { err in
                if let e = err as? MicStreamer.StartError { failureB.append(e) }
            }
        }
        backend.hasDevice = false
        mic.handleConfigurationChange()
        #expect(failureA == [.noInputDevice])
        #expect(failureB.isEmpty)

        // Start Run B and fire a stale guarded route change and runtime failure
        // from Run A (whose validity token is now false).
        backend.onStop = nil
        backend.hasDevice = true
        try mic.start()
        #expect(mic.running)
        let startsBefore = backend.startCount
        backend.onGuardedConfigurationChange?({ false })
        backend.onRuntimeFailure?(MicStreamer.StartError.unavailable, { false })
        #expect(mic.running)
        #expect(backend.startCount == startsBefore)
        #expect(failureB.isEmpty)
        mic.stop()
    }

    @Test(arguments: [false, true])
    func guardedRetryOutlivesItsTornDownListener(lateNotification: Bool) throws {
        let backend = FakeAudioBackend()
        let mic = MicStreamer(backend: backend)
        var work: [DispatchWorkItem] = []
        mic.scheduleRecovery = { _, item in work.append(item) }
        var failures = 0
        mic.onFailure = { _ in failures += 1 }
        try mic.start()
        defer { mic.stop() }

        var current = true
        backend.onStop = { current = false } // Removing the old HAL listeners invalidates their token.
        backend.hasDevice = false
        backend.onGuardedConfigurationChange?({ current })
        try #require(work.count == 1)
        work.removeFirst().perform()
        #expect(!current && !mic.running && mic.wantRunning)
        try #require(work.count == 1)
        let retry = work.removeFirst()
        if lateNotification {
            backend.onGuardedConfigurationChange?({ current })
            #expect(work.isEmpty && !retry.isCancelled)
        }
        backend.hasDevice = true
        retry.perform()
        #expect(mic.running && mic.wantRunning && backend.startCount == 2)
        #expect(failures == 0)
    }

    @Test func guardedRouteFailureFinishesAtTheRetryLimit() throws {
        let backend = FakeAudioBackend()
        let mic = MicStreamer(backend: backend)
        var work: [DispatchWorkItem] = []
        mic.scheduleRecovery = { _, item in work.append(item) }
        mic.maxRouteChangeRetries = 1
        var failures: [MicStreamer.StartError] = []
        mic.onFailure = { if let e = $0 as? MicStreamer.StartError { failures.append(e) } }
        try mic.start()
        defer { mic.stop() }

        var current = true
        backend.onStop = { current = false }
        backend.hasDevice = false
        backend.onGuardedConfigurationChange?({ current })
        try #require(work.count == 1)
        work.removeFirst().perform()
        try #require(work.count == 1)
        let retry = work.removeFirst()
        retry.perform()
        #expect(failures == [.noInputDevice] && work.isEmpty)
        #expect(!mic.running && !mic.wantRunning && mic.lastFailure as? MicStreamer.StartError == .noInputDevice)
    }

    @Test func guardedListenerExpiringDuringDebounceLeavesRecordingIntact() throws {
        let backend = FakeAudioBackend()
        let mic = MicStreamer(backend: backend)
        var pending: DispatchWorkItem?
        mic.scheduleRecovery = { _, item in pending = item }
        try mic.start()
        defer { mic.stop() }
        var current = true
        backend.onGuardedConfigurationChange?({ current && mic.running })
        current = false
        let first = try #require(pending)
        first.perform()
        #expect(mic.running && backend.startCount == 1 && backend.stopCount == 0)
    }

    @Test func selectionFailureWithDevicePresentReportsUnavailable() {
        let backend = FakeAudioBackend(rate: 48_000)
        backend.hasDevice = true
        backend.currentFormat = AVAudioFormat()
        backend.lastSelectionError = MicStreamer.StartError.unavailable
        let mic = MicStreamer(backend: backend)
        #expect(throws: MicStreamer.StartError.unavailable) {
            try mic.start()
        }
        #expect(!mic.running)
    }

    @Test func discardPendingAudioDropsQueuedUpstreamCaptureFrames() throws {
        let format = try #require(AVAudioFormat(standardFormatWithSampleRate: 24_000, channels: 1))
        let captureQueue = DispatchQueue(label: "test.capture.discard")
        let backend = FakeAudioBackend(rate: 24_000)
        let mic = MicStreamer(backend: backend)
        let lock = NSLock()
        var received: [Data] = []
        mic.onChunk = { chunk in lock.withLock { received.append(chunk) } }

        try mic.start()
        let tap = try #require(backend.tapHandler)
        let context = CoreAudioRenderContext(
            unit: nil,
            format: format,
            maxFrames: 4096,
            captureQueue: captureQueue,
            handler: tap
        )
        backend.onDiscardPendingCapture = { context.discardPending() }

        let oldFrames = [Float](repeating: 0.5, count: 480)
        let newFrames = [Float](repeating: -0.25, count: 480)
        let oldEpoch = try #require(context.currentDiscardEpochNonBlocking())
        let gate = DispatchSemaphore(value: 0)
        let inQueue = DispatchSemaphore(value: 0)
        captureQueue.async {
            inQueue.signal()
            gate.wait()
        }
        #expect(inQueue.wait(timeout: .now() + 2) == .success)

        // Enqueue stale +0.5 audio while captureQueue is blocked behind gate.
        let enqueuedOld = oldFrames.withUnsafeBufferPointer { buf in
            context.enqueue(channels: [UnsafeMutablePointer(mutating: buf.baseAddress!)], frames: 480)
        }
        #expect(enqueuedOld)

        // Discard advances the epoch before waiting for the capture queue.
        // Keep that queue blocked until the old slot is actually stale.
        let discarded = DispatchSemaphore(value: 0)
        DispatchQueue.global().async {
            mic.discardPendingAudio()
            discarded.signal()
        }
        let deadline = DispatchTime.now() + 2
        var invalidated = false
        while DispatchTime.now() < deadline {
            if let epoch = context.currentDiscardEpochNonBlocking(), epoch != oldEpoch {
                invalidated = true
                break
            }
            Thread.sleep(forTimeInterval: 0.001)
        }
        gate.signal()
        #expect(invalidated)
        #expect(discarded.wait(timeout: deadline) == .success)

        // Now enqueue -0.25 audio for the new session and stop to flush.
        let enqueuedNew = newFrames.withUnsafeBufferPointer { buf in
            context.enqueue(channels: [UnsafeMutablePointer(mutating: buf.baseAddress!)], frames: 480)
        }
        #expect(enqueuedNew)
        context.stopAndDrain()
        mic.stop()

        let chunks = lock.withLock { received }
        #expect(chunks.map(\.count) == [960])
        let firstSample = chunks.first?.withUnsafeBytes {
            Int16(littleEndian: $0.loadUnaligned(as: Int16.self))
        }
        #expect(firstSample == -8_192)
    }

    @Test func inFlightRenderBeforeDiscardIsRejectedAfterDiscardCompletes() throws {
        let format = try #require(AVAudioFormat(standardFormatWithSampleRate: 24_000, channels: 1))
        let captureQueue = DispatchQueue(label: "test.capture.inflight")
        let backend = FakeAudioBackend(rate: 24_000)
        let mic = MicStreamer(backend: backend)
        let lock = NSLock()
        var received: [Data] = []
        mic.onChunk = { chunk in lock.withLock { received.append(chunk) } }

        try mic.start()
        let tap = try #require(backend.tapHandler)
        let context = CoreAudioRenderContext(
            unit: nil,
            format: format,
            maxFrames: 4096,
            captureQueue: captureQueue,
            handler: tap
        )
        backend.onDiscardPendingCapture = { context.discardPending() }

        let oldFrames = [Float](repeating: 0.5, count: 480)
        let newFrames = [Float](repeating: -0.25, count: 480)

        // Capture renderEpoch before AudioUnitRender, then run discardPendingAudio()
        // to completion before enqueue() executes with the rendered old frames.
        let staleEpoch = try #require(context.currentDiscardEpochNonBlocking())
        mic.discardPendingAudio()

        let acceptedOld = oldFrames.withUnsafeBufferPointer { buf in
            context.enqueue(channels: [UnsafeMutablePointer(mutating: buf.baseAddress!)],
                            frames: 480, expectedEpoch: staleEpoch)
        }
        #expect(!acceptedOld)

        let freshEpoch = try #require(context.currentDiscardEpochNonBlocking())
        let acceptedNew = newFrames.withUnsafeBufferPointer { buf in
            context.enqueue(channels: [UnsafeMutablePointer(mutating: buf.baseAddress!)],
                            frames: 480, expectedEpoch: freshEpoch)
        }
        #expect(acceptedNew)
        context.stopAndDrain()
        mic.stop()

        let chunks = lock.withLock { received }
        #expect(chunks.map(\.count) == [960])
        let firstSample = chunks.first?.withUnsafeBytes {
            Int16(littleEndian: $0.loadUnaligned(as: Int16.self))
        }
        #expect(firstSample == -8_192)
    }

    @Test func renderContextCapsBacklogAndReportsPersistentRenderErrorsOnce() throws {
        let format = try #require(AVAudioFormat(standardFormatWithSampleRate: 24_000, channels: 1))
        let captureQueue = DispatchQueue(label: "test.capture.bounded")
        let lock = NSLock()
        var delivered = 0
        var renderFailures: [OSStatus] = []
        let context = CoreAudioRenderContext(
            unit: nil,
            format: format,
            maxFrames: 4096,
            slotCount: 4,
            captureQueue: captureQueue,
            handler: { _ in lock.withLock { delivered += 1 } },
            onRenderFailure: { status in lock.withLock { renderFailures.append(status) } }
        )

        let gate = DispatchSemaphore(value: 0)
        let entered = DispatchSemaphore(value: 0)
        captureQueue.async {
            entered.signal()
            gate.wait()
        }
        #expect(entered.wait(timeout: .now() + 2) == .success)

        let samples = [Float](repeating: 0.25, count: 480)
        var accepted = 0
        samples.withUnsafeBufferPointer { buf in
            let ptr = UnsafeMutablePointer(mutating: buf.baseAddress!)
            for _ in 0..<20 {
                if context.enqueue(channels: [ptr], frames: 480) { accepted += 1 }
            }
        }
        #expect(accepted == 4)

        for _ in 0..<20 {
            context.recordRenderError(kAudioUnitErr_TooManyFramesToProcess)
        }

        gate.signal()
        context.stopAndDrain()
        let (finalDelivered, finalFailures) = lock.withLock { (delivered, renderFailures) }
        #expect(finalDelivered == 4)
        #expect(finalFailures == [kAudioUnitErr_TooManyFramesToProcess])

        // Verify MicStreamer routes runtime failure through onFailure and stops cleanly.
        let backend = FakeAudioBackend(rate: 24_000)
        let mic = MicStreamer(backend: backend)
        var reported: [MicStreamer.StartError] = []
        mic.onFailure = { err in
            if let e = err as? MicStreamer.StartError { reported.append(e) }
            mic.stop()
        }
        try mic.start()
        backend.onRuntimeFailure?(MicStreamer.StartError.unavailable, { true })
        #expect(!mic.running)
        #expect(reported == [.unavailable])
    }

    @Test func stopWaitsForInFlightFailureTeardownAndExposesTerminalFailure() throws {
        let backend = FakeAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        mic.maxRouteChangeRetries = 0
        let enteredBackendStop = DispatchSemaphore(value: 0)
        let releaseBackendStop = DispatchSemaphore(value: 0)
        let callbackGate = DispatchSemaphore(value: 0)
        let failureDelivered = DispatchSemaphore(value: 0)

        mic.onFailure = { _ in
            callbackGate.wait()
            failureDelivered.signal()
        }
        try mic.start()
        #expect(mic.lastFailure == nil)

        backend.onStop = {
            enteredBackendStop.signal()
            releaseBackendStop.wait()
        }
        backend.hasDevice = false
        DispatchQueue.global().async {
            mic.handleConfigurationChange()
        }
        #expect(enteredBackendStop.wait(timeout: .now() + 2) == .success)

        // Release backend.stop() shortly after stop() starts waiting on lifecycle.
        DispatchQueue.global().asyncAfter(deadline: .now() + 0.02) {
            releaseBackendStop.signal()
        }
        mic.stop()
        // Even while onFailure is blocked on callbackGate, lastFailure is already set.
        #expect(mic.lastFailure as? MicStreamer.StartError == .noInputDevice)
        callbackGate.signal()
        #expect(failureDelivered.wait(timeout: .now() + 2) == .success)

        // Starting a fresh capture clears lastFailure.
        backend.onStop = nil
        backend.hasDevice = true
        try mic.start()
        #expect(mic.lastFailure == nil)
        mic.stop()
    }

    @Test func renderContextStopAndDrainOnCaptureQueueDoesNotTrap() throws {
        let format = try #require(AVAudioFormat(standardFormatWithSampleRate: 24_000, channels: 1))
        let captureQueue = DispatchQueue(label: "test.capture.reentrant-stop")
        var delivered = 0
        let context = CoreAudioRenderContext(
            unit: nil,
            format: format,
            maxFrames: 4096,
            captureQueue: captureQueue,
            handler: { _ in delivered += 1 }
        )
        let frames = [Float](repeating: 0.25, count: 480)
        frames.withUnsafeBufferPointer { buf in
            let ptr = UnsafeMutablePointer(mutating: buf.baseAddress!)
            _ = context.enqueue(channels: [ptr], frames: 480)
        }
        captureQueue.sync {
            context.stopAndDrain()
        }
        #expect(delivered == 1)
    }
}
