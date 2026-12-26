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
    var onRecoverableRenderFailure: ((Error, @escaping () -> Bool) -> Void)?
    var onRuntimeFailure: ((Error, @escaping () -> Bool) -> Void)?
    var resolvedDeviceIDOverride: UInt32?
    var onBeforeStart: (() -> Void)?

    init(rate: Double = 48_000) {
        self.currentFormat = AVAudioFormat(standardFormatWithSampleRate: rate, channels: 1)!
    }

    func requestAccess() {}
    func hasInputDevice(_ deviceID: UInt32?) -> Bool { hasDevice }
    func resolvedInputDeviceID(for deviceID: UInt32?) -> UInt32? { resolvedDeviceIDOverride ?? deviceID }
    func selectDevice(_ deviceID: UInt32?) { selectedDevices.append(deviceID) }
    func tapFormat() -> AVAudioFormat { currentFormat }
    func installTap(format: AVAudioFormat, handler: @escaping (AVAudioPCMBuffer) -> Void) throws {
        tapHandler = handler
    }
    func start() throws {
        onBeforeStart?()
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

        // Start discardPendingAudio() on another thread and release captureQueue so
        // discardPending() bumps the epoch and drains stale queued slots before returning.
        let discarded = DispatchSemaphore(value: 0)
        DispatchQueue.global().async {
            mic.discardPendingAudio()
            discarded.signal()
        }
        Thread.sleep(forTimeInterval: 0.02)
        gate.signal()
        #expect(discarded.wait(timeout: .now() + 2) == .success)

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

    @Test func coreAudioBackendTapFormatReflectsLiveSampleRateAndAliveChanges() throws {
        let stateLock = NSLock()
        var alive: [UInt32: Bool] = [49: true, 88: true]
        var channels: [UInt32: Int] = [49: 1, 88: 1]
        var rates: [UInt32: Double] = [49: 48_000, 88: 48_000]
        var defaultDev: UInt32? = 49

        let backend = CoreAudioInputBackend(
            inputChannels: { id in stateLock.withLock { channels[id] ?? 0 } },
            defaultDeviceID: { stateLock.withLock { defaultDev } },
            isDeviceAlive: { id in stateLock.withLock { alive[id] ?? false } },
            nominalSampleRate: { id in stateLock.withLock { rates[id] } },
            addPropertyListener: { _, _, _, _ in noErr },
            removePropertyListener: { _, _, _, _ in noErr }
        )

        let fmt48 = try #require(AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1))
        backend.seedStagedRouteForTesting(
            deviceID: 49,
            preferredDeviceID: nil,
            followingDefault: true,
            format: fmt48,
            inputChannels: 1
        )
        #expect(backend.tapFormat().sampleRate == 48_000)

        // Bluetooth switches sample rate from 48 kHz -> 16 kHz before selectDevice runs again.
        stateLock.withLock { rates[49] = 16_000 }
        #expect(backend.tapFormat().sampleRate == 16_000)

        // Secondary Bluetooth switch 16 kHz -> 8 kHz is also reflected live.
        stateLock.withLock { rates[49] = 8_000 }
        #expect(backend.tapFormat().sampleRate == 8_000)

        // Device unplugged (dead) must report invalid 0 Hz format rather than frozen staged format.
        stateLock.withLock {
            alive[49] = false
            channels[49] = 0
            defaultDev = nil
        }
        #expect(backend.tapFormat().sampleRate == 0)
    }

    @Test func coreAudioBackendInstallTapRejectsDriftedFormatBetweenSelectAndInstall() throws {
        let backend = CoreAudioInputBackend(
            inputChannels: { $0 == 49 ? 1 : 0 },
            defaultDeviceID: { 49 },
            isDeviceAlive: { _ in true },
            nominalSampleRate: { _ in 16_000 },
            addPropertyListener: { _, _, _, _ in noErr },
            removePropertyListener: { _, _, _, _ in noErr }
        )
        let fmt48 = try #require(AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1))
        let fmt16 = try #require(AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1))
        backend.seedStagedRouteForTesting(
            deviceID: 49,
            preferredDeviceID: nil,
            followingDefault: true,
            format: fmt48,
            inputChannels: 1
        )
        // Hardware switched to 16 kHz between selectDevice (staged 48 kHz) and installTap:
        // installTap must refuse mismatched format and tear down staged unit so MicStreamer retries cleanly.
        #expect(backend.tapFormat().sampleRate == 16_000)
        #expect(throws: MicStreamer.StartError.unavailable) {
            try backend.installTap(format: fmt16) { _ in }
        }
        #expect(backend.tapFormat().sampleRate == 0)
    }

    @Test func coreAudioRenderFailureTriggersRouteRecoveryInsteadOfImmediatelyKillingSession() throws {
        let stateLock = NSLock()
        let channels: [UInt32: Int] = [49: 1]
        let rates: [UInt32: Double] = [49: 48_000]
        let queue = DispatchQueue(label: "test.coreaudio.render.recovery")
        let backend = CoreAudioInputBackend(
            inputChannels: { id in stateLock.withLock { channels[id] ?? 0 } },
            defaultDeviceID: { 49 },
            isDeviceAlive: { _ in true },
            nominalSampleRate: { id in stateLock.withLock { rates[id] } },
            addPropertyListener: { _, _, _, _ in noErr },
            removePropertyListener: { _, _, _, _ in noErr },
            listenerQueue: queue
        )
        let fmt48 = try #require(AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1))
        let token = backend.seedStagedRouteForTesting(
            deviceID: 49,
            preferredDeviceID: nil,
            followingDefault: true,
            format: fmt48,
            inputChannels: 1
        )

        let done = DispatchSemaphore(value: 0)
        var runtimeFailures = 0
        var routeRecoveries = 0
        backend.onRuntimeFailure = { _, _ in
            stateLock.withLock { runtimeFailures += 1 }
            done.signal()
        }
        backend.onGuardedConfigurationChange = { isValid in
            if isValid() {
                stateLock.withLock { routeRecoveries += 1 }
            }
            done.signal()
        }

        // Simulate 10 AudioUnitRender errors arriving ~30ms after USB unplug / Bluetooth HFP switch.
        backend.handleRenderFailure(status: kAudioHardwareBadDeviceError, token: token)
        #expect(done.wait(timeout: .now() + 2) == .success)

        // A render error burst must route through guarded recovery, NOT immediately kill the session via onRuntimeFailure.
        let (failures, recoveries) = stateLock.withLock { (runtimeFailures, routeRecoveries) }
        #expect(failures == 0)
        #expect(recoveries == 1)
    }

    @Test func micStreamerQuietWindowAndPendingRebuildCatchSameRateDefaultSwapAndSecondBluetoothSwitch() throws {
        let backend = FakeAudioBackend(rate: 48_000)
        backend.resolvedDeviceIDOverride = 49
        let mic = MicStreamer(backend: backend)
        var now: TimeInterval = 100.0
        mic.clockNow = { now }
        mic.selfNotificationQuietWindow = 0.25

        var scheduled: [DispatchWorkItem] = []
        let schedLock = NSLock()
        mic.scheduleRecovery = { _, work in
            schedLock.withLock { scheduled.append(work) }
        }

        try mic.start()
        #expect(mic.running)

        // Rebuild once (e.g. initial Bluetooth switch to 16 kHz) to enter the 250ms quiet window.
        backend.currentFormat = AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1)!
        mic.handleConfigurationChange()
        #expect(backend.startCount == 2)

        // Inside the 250ms quiet window, an unchanged self-notification is suppressed.
        now += 0.05
        backend.onConfigurationChange?()
        #expect(schedLock.withLock { scheduled.isEmpty })

        // Still inside the quiet window, system default switches to a different physical mic (49 -> 88)
        // that happens to share the same 16 kHz / 1ch format -> MUST NOT be swallowed.
        backend.resolvedDeviceIDOverride = 88
        backend.onConfigurationChange?()
        let swapWork = try #require(schedLock.withLock { scheduled.popLast() })
        swapWork.perform()
        #expect(backend.startCount == 3)

        // During rebuild (isRebuilding == true), a secondary Bluetooth sample-rate switch (16 kHz -> 8 kHz)
        // sets pendingConfigChange -> rebuild must notice the live drift and schedule a follow-up rebuild.
        var injectedPending = false
        backend.onBeforeStart = { [weak backend] in
            guard !injectedPending, let backend else { return }
            injectedPending = true
            backend.currentFormat = AVAudioFormat(standardFormatWithSampleRate: 8_000, channels: 1)!
            backend.onConfigurationChange?()
        }
        now += 1.0
        mic.handleConfigurationChange()
        let followUp = try #require(schedLock.withLock { scheduled.popLast() })
        backend.onBeforeStart = nil
        followUp.perform()
        #expect(backend.startCount == 5)
        mic.stop()
    }

    @Test func coreAudioBackendConcurrentCallbacksDeviceIDAndTapFormatStressTest() throws {
        let stateLock = NSLock()
        var rate: Double = 48_000
        var defaultDev: UInt32? = 49
        let queue = DispatchQueue(label: "test.coreaudio.stress")
        let backend = CoreAudioInputBackend(
            inputChannels: { id in (id == 49 || id == 88) ? 1 : 0 },
            defaultDeviceID: { stateLock.withLock { defaultDev } },
            isDeviceAlive: { _ in true },
            nominalSampleRate: { _ in stateLock.withLock { rate } },
            addPropertyListener: { _, _, _, _ in noErr },
            removePropertyListener: { _, _, _, _ in noErr },
            listenerQueue: queue
        )
        let fmt48 = try #require(AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1))
        let fmt16 = try #require(AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1))
        var token = backend.seedStagedRouteForTesting(deviceID: 49, format: fmt48, inputChannels: 1)

        let group = DispatchGroup()
        let tokenLock = NSLock()
        let q1 = DispatchQueue(label: "test.coreaudio.stress.t1")
        let q2 = DispatchQueue(label: "test.coreaudio.stress.t2")
        let q3 = DispatchQueue(label: "test.coreaudio.stress.t3")

        // Thread 1: mutates callbacks & preferred device / staged route concurrently
        group.enter()
        q1.async {
            for i in 0..<250 {
                backend.onConfigurationChange = (i % 2 == 0) ? {} : nil
                backend.onGuardedConfigurationChange = (i % 2 == 0) ? { _ = $0() } : nil
                backend.onRecoverableRenderFailure = (i % 2 == 0) ? { _, valid in _ = valid() } : nil
                backend.onRuntimeFailure = (i % 2 == 0) ? { _, valid in _ = valid() } : nil
                let nextToken = backend.seedStagedRouteForTesting(
                    deviceID: (i % 2 == 0) ? 49 : 88,
                    preferredDeviceID: (i % 3 == 0) ? 49 : nil,
                    followingDefault: i % 3 != 0,
                    format: (i % 2 == 0) ? fmt48 : fmt16,
                    inputChannels: 1
                )
                tokenLock.withLock { token = nextToken }
            }
            group.leave()
        }

        // Thread 2: reads tapFormat(), lastSelectionError, resolvedInputDeviceID concurrently
        group.enter()
        q2.async {
            for i in 0..<250 {
                stateLock.withLock {
                    rate = (i % 2 == 0) ? 48_000 : 16_000
                    defaultDev = (i % 2 == 0) ? 49 : 88
                }
                _ = backend.tapFormat()
                _ = backend.lastSelectionError
                _ = backend.resolvedInputDeviceID(for: nil)
            }
            group.leave()
        }

        // Thread 3: triggers HAL route notifications and render failures concurrently
        group.enter()
        q3.async {
            for i in 0..<250 {
                let currentToken = tokenLock.withLock { token }
                backend.handleHALNotification(
                    change: (i % 2 == 0) ? .sampleRateChanged : .defaultInputChanged,
                    token: currentToken
                )
                backend.handleRenderFailure(status: kAudioHardwareBadDeviceError, token: currentToken)
            }
            group.leave()
        }

        #expect(group.wait(timeout: .now() + 10) == .success)
        backend.removeRouteListeners()
        queue.sync {}
        backend.onConfigurationChange = nil
        backend.onGuardedConfigurationChange = nil
        backend.onRecoverableRenderFailure = nil
        backend.onRuntimeFailure = nil
    }

    @Test func micStreamerRenderErrorBurstRecoversSessionAndPersistentFailuresTripCircuitBreaker() throws {
        let backend = FakeAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        mic.routeChangeDebounceDelay = 0.18
        mic.maxRouteChangeRetries = 2
        mic.maxConsecutiveRenderFailureRecoveries = 2

        var scheduled: [(TimeInterval, DispatchWorkItem)] = []
        let schedLock = NSLock()
        mic.scheduleRecovery = { delay, work in
            schedLock.withLock { scheduled.append((delay, work)) }
        }

        var chunks: [Data] = []
        var failures: [MicStreamer.StartError] = []
        let cbLock = NSLock()
        mic.onChunk = { d in cbLock.withLock { chunks.append(d) } }
        mic.onFailure = { err in
            if let e = err as? MicStreamer.StartError {
                cbLock.withLock { failures.append(e) }
            }
        }

        try mic.start()
        // Deliver valid audio on healthy stream before USB unplug / Bluetooth HFP switch.
        backend.tapHandler?(try toneBuffer(format: backend.currentFormat))
        #expect(mic.running && mic.wantRunning)

        // 10 AudioUnitRender errors arrive (~30ms) BEFORE the 260ms HAL debounce:
        // must schedule debounced recovery and keep session alive (no terminal failure!).
        backend.currentFormat = AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1)!
        backend.onRecoverableRenderFailure?(MicStreamer.StartError.unavailable, { true })
        #expect(mic.wantRunning)
        #expect(cbLock.withLock { failures.isEmpty })
        let recovery1 = try #require(schedLock.withLock { scheduled.popLast() })
        #expect(abs(recovery1.0 - 0.18) < 0.001)

        // A second render failure while recovery1 is already pending does not double-schedule or kill.
        backend.onRecoverableRenderFailure?(MicStreamer.StartError.unavailable, { true })
        #expect(schedLock.withLock { scheduled.isEmpty })
        #expect(cbLock.withLock { failures.isEmpty })

        // Route recovery executes -> rebuilds cleanly at 16 kHz and streams fresh audio.
        recovery1.1.perform()
        #expect(mic.running && mic.wantRunning && backend.startCount == 2)
        let chunksBefore = cbLock.withLock { chunks.count }
        backend.tapHandler?(try toneBuffer(format: backend.currentFormat))
        mic.discardPendingAudio()
        #expect(cbLock.withLock { chunks.count } > chunksBefore)

        // Now simulate a permanently broken device: rebuilds succeed but produce ZERO valid frames
        // and immediately hit render error bursts -> trips circuit breaker after maxConsecutiveRenderFailureRecoveries.
        backend.onRecoverableRenderFailure?(MicStreamer.StartError.unavailable, { true }) // consecutive = 1 (had audio)
        try #require(schedLock.withLock { scheduled.popLast() }).1.perform()
        #expect(mic.wantRunning && cbLock.withLock { failures.isEmpty })

        // Rebuild produced 0 audio frames -> consecutive = 2 (still within limit 2)
        backend.onRecoverableRenderFailure?(MicStreamer.StartError.unavailable, { true })
        try #require(schedLock.withLock { scheduled.popLast() }).1.perform()
        #expect(mic.wantRunning && cbLock.withLock { failures.isEmpty })

        // Still 0 audio frames -> consecutive = 3 > 2 -> circuit breaker escalates to terminal failure!
        backend.onRecoverableRenderFailure?(MicStreamer.StartError.unavailable, { true })
        #expect(!mic.running && !mic.wantRunning)
        #expect(cbLock.withLock { failures } == [.unavailable])
    }
}
