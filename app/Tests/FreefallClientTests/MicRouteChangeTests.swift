import AVFoundation
import Testing
@testable import FreefallClient

private final class FakeAudioBackend: AudioInputBackend {
    var permission: AVAuthorizationStatus = .authorized
    var hasDevice = true
    var currentFormat: AVAudioFormat
    var selectedDevices: [UInt32?] = []
    var startCount = 0
    var stopCount = 0
    var removeTapCount = 0
    var startError: Error?
    var tapHandler: ((AVAudioPCMBuffer) -> Void)?
    var onConfigurationChange: (() -> Void)?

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
    func stop() { stopCount += 1 }
    func removeTap() { removeTapCount += 1; tapHandler = nil }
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
}
