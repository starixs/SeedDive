import AVFoundation
import CoreAudio
import Foundation
import Testing
@testable import FreefallClient

// The backend and its callbacks use only generated mono samples. No engine
// is started and no system permission is read or requested by these tests.
@Suite struct RecordingLifecycleTests {
    final class Input: AudioInputBackend {
        enum Failure: Error { case scripted }

        var permission: AVAuthorizationStatus = .authorized
        var inputAvailable = true
        var checkedDeviceIDs: [UInt32?] = []
        var format = AVAudioFormat(standardFormatWithSampleRate: 24_000, channels: 1)!
        var calls: [String] = []
        var taps: [(AVAudioPCMBuffer) -> Void] = []
        var beforeInstall: (() throws -> Void)?
        var beforeStart: (() throws -> Void)?
        var onStop: (() -> Void)?
        var removed: (() -> Void)?

        func requestAccess() { calls.append("request") }
        func hasInputDevice(_ deviceID: UInt32?) -> Bool {
            checkedDeviceIDs.append(deviceID)
            return inputAvailable
        }
        func selectDevice(_ id: UInt32?) { calls.append("select") }
        func tapFormat() -> AVAudioFormat { format }

        func installTap(format: AVAudioFormat, handler: @escaping (AVAudioPCMBuffer) -> Void) throws {
            calls.append("install")
            try beforeInstall?()
            taps.append(handler)
        }

        func start() throws {
            calls.append("start")
            try beforeStart?()
        }

        func stop() {
            calls.append("stop")
            onStop?()
        }

        func removeTap() {
            calls.append("remove")
            removed?()
        }
    }

    private func samples(_ n: Int, _ level: Float) -> AVAudioPCMBuffer {
        let format = AVAudioFormat(standardFormatWithSampleRate: 24_000, channels: 1)!
        let buf = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(n))!
        buf.frameLength = AVAudioFrameCount(n)
        for i in 0..<n { buf.floatChannelData![0][i] = level }
        return buf
    }

    @Test func permissionPrecedesDeviceSelectionAndRequiresRetry() throws {
        let backend = Input()
        let mic = MicStreamer(backend: backend)
        backend.permission = .notDetermined
        #expect(throws: MicStreamer.StartError.requested) { try mic.start() }
        backend.permission = .denied
        #expect(throws: MicStreamer.StartError.permission) { try mic.start() }
        backend.permission = .authorized
        #expect(backend.calls == ["request"])
        #expect(!mic.running)

        try mic.start()
        try mic.start()
        #expect(mic.running)
        mic.stop()
        mic.stop()
        #expect(!mic.running)
        #expect(backend.calls == ["request", "select", "install", "start", "stop", "remove"])
    }

    @Test func aFailedStartDiscardsEarlyAndLateBuffers() throws {
        let backend = Input()
        let mic = MicStreamer(backend: backend)
        let early = samples(984, 0.5)
        var received: [Data] = []
        var levels = 0
        mic.onLevel = { _ in levels += 1 }
        mic.onChunk = { received.append($0) }
        backend.beforeStart = { [unowned backend] in
            backend.taps[0](early)
            throw Input.Failure.scripted
        }
        #expect(throws: Input.Failure.self) { try mic.start() }
        mic.stop()
        #expect(backend.calls == ["select", "install", "start", "remove"])
        #expect(!mic.running)
        #expect(levels == 0 && received.isEmpty)

        let fresh = samples(240, -0.25)
        backend.beforeStart = { [unowned backend] in backend.taps[1](fresh) }
        try mic.start()
        backend.taps[0](early)
        mic.stop()
        #expect(levels == 1)
        #expect(received == [PCMChunker.littleEndian(Array(repeating: -8_192, count: 240))])
    }

    @Test func finalTapInsideStopCompletesAPacketBeforeTheTail() throws {
        let backend = Input()
        let mic = MicStreamer(backend: backend)
        var first: [Data] = []
        var second: [Data] = []
        mic.onChunk = { first.append($0) }
        try mic.start()
        let old = try #require(backend.taps.last)
        old(samples(720, 0))  // 30 ms
        let last = samples(264, 0.5)  // 11 ms
        backend.onStop = { old(last) }
        mic.stop()
        #expect(first.map(\.count) == [960, 960, 48])
        #expect(first.reduce(Data(), +) == PCMChunker.littleEndian(
            Array(repeating: 0, count: 720) + Array(repeating: 16_384, count: 264)))

        backend.onStop = nil
        mic.onChunk = { second.append($0) }
        try mic.start()
        let fresh = try #require(backend.taps.last)
        old(last)
        fresh(samples(240, -0.25))
        mic.stop()
        fresh(last)
        #expect(first.count == 3)
        #expect(second == [PCMChunker.littleEndian(Array(repeating: -8_192, count: 240))])
    }

    @Test(arguments: [24_000.0, 44_100.0, 48_000.0])
    func reconnectDropsThePartialPacketWithoutRestartingTheTap(rate: Double) throws {
        let backend = Input()
        backend.format = try #require(AVAudioFormat(standardFormatWithSampleRate: rate, channels: 1))
        let mic = MicStreamer(backend: backend)
        func buffer(_ level: Float) throws -> AVAudioPCMBuffer {
            let n = AVAudioFrameCount(rate / 100)
            let buf = try #require(AVAudioPCMBuffer(pcmFormat: backend.format, frameCapacity: n))
            buf.frameLength = n
            for i in 0..<Int(n) { buf.floatChannelData![0][i] = level }
            return buf
        }

        func capture(afterReconnect: Bool) throws -> Data {
            var received = Data()
            mic.onChunk = { received.append($0) }
            try mic.start()
            defer { if mic.running { mic.stop() } }
            let tap = try #require(backend.taps.last)
            if afterReconnect {
                tap(try buffer(0.5))  // Half of a 20 ms packet belongs to the retired session.
                mic.discardPendingAudio()
            }
            tap(try buffer(-0.25))
            tap(try buffer(-0.25))
            mic.stop()
            return received
        }

        let fresh = try capture(afterReconnect: false)
        try #require(!fresh.isEmpty)
        let resumed = try capture(afterReconnect: true)
        #expect(resumed == fresh)
        #expect(backend.taps.count == 2)
    }

    @Test func aSlowConsumerDoesNotHoldTheTapAndStopDrainsInOrder() throws {
        let backend = Input()
        let mic = MicStreamer(backend: backend)
        let entered = DispatchSemaphore(value: 0)
        let release = DispatchSemaphore(value: 0)
        let complete = DispatchSemaphore(value: 0)
        let removed = DispatchSemaphore(value: 0)
        let stopped = DispatchSemaphore(value: 0)
        let lock = NSLock()
        var levels = 0
        var packets: [Data] = []
        mic.onLevel = { _ in
            let first = lock.withLock { levels += 1; return levels == 1 }
            if first {
                entered.signal()
                #expect(release.wait(timeout: .now() + 8) == .success)
            }
        }
        mic.onChunk = { packet in lock.withLock { packets.append(packet) } }
        backend.removed = { removed.signal() }
        try mic.start()
        let tap = try #require(backend.taps.last)
        let silent = samples(2_400, 0)
        let signal = samples(2_400, 0.5)
        Thread {
            tap(silent)
            tap(silent)
            tap(signal)
            complete.signal()
        }.start()
        // A blocked consumer must not keep either later buffer out of the tap.
        let began = entered.wait(timeout: .now() + 3)
        let delivered = complete.wait(timeout: .now() + 3)
        Thread {
            mic.stop()
            stopped.signal()
        }.start()
        let detached = removed.wait(timeout: .now() + 3)
        let returned = stopped.wait(timeout: .now())
        release.signal()
        #expect(began == .success && delivered == .success && detached == .success)
        try #require(returned == .timedOut)
        try #require(stopped.wait(timeout: .now() + 3) == .success)
        let (count, captured) = lock.withLock { (levels, packets) }
        #expect(count == 3)
        #expect(captured.map(\.count) == Array(repeating: 960, count: 15))
        let expected = Array<Int16>(repeating: 0, count: 4_800) + Array(repeating: 16_384, count: 2_400)
        #expect(captured.reduce(Data(), +) == PCMChunker.littleEndian(expected))
    }

    @Test func invalidTapFormatRefusesToInstallTapAndStaysStopped() {
        let backend = Input()
        backend.format = AVAudioFormat()
        let mic = MicStreamer(backend: backend)
        #expect(throws: MicStreamer.StartError.noInputDevice) {
            try mic.start()
        }
        #expect(!mic.running)
        #expect(!backend.calls.contains("install") && !backend.calls.contains("start"))
    }

    @Test func missingInputDeviceThrowsBeforeSelectingOrInstallingTap() {
        let backend = Input()
        backend.inputAvailable = false
        let mic = MicStreamer(backend: backend)
        mic.deviceID = 42
        #expect(!mic.hasInputDevice)
        #expect(throws: MicStreamer.StartError.noInputDevice) {
            try mic.start()
        }
        #expect(!mic.running)
        #expect(backend.calls.isEmpty)
        #expect(backend.checkedDeviceIDs == [42, 42])
    }

    @Test func installTapFailureLeavesStreamerStoppedWithoutStartingEngine() {
        let backend = Input()
        backend.beforeInstall = { throw MicStreamer.StartError.unavailable }
        let mic = MicStreamer(backend: backend)
        #expect(throws: MicStreamer.StartError.unavailable) {
            try mic.start()
        }
        #expect(!mic.running)
        #expect(backend.calls == ["select", "install"])
    }

    @Test func tryObjCConvertsNSExceptionToSwiftError() {
        var caught: NSError?
        do {
            try tryObjC {
                NSException(
                    name: NSExceptionName("com.apple.coreaudio.avfaudio"),
                    reason: "input hw format invalid",
                    userInfo: nil
                ).raise()
            }
        } catch let error as NSError {
            caught = error
        }
        #expect(caught != nil)
        #expect(caught?.localizedDescription == "input hw format invalid")
        #expect(caught?.userInfo["NSExceptionName"] as? String == "com.apple.coreaudio.avfaudio")
    }

    @Test func coreAudioBackendResolvesDevicesFiltersRouteChangesAndBuildsFormats() throws {
        var channelsByDevice: [UInt32: Int] = [49: 1, 75: 2]
        var aliveByDevice: [UInt32: Bool] = [49: true, 75: true]
        var rateByDevice: [UInt32: Double] = [49: 16_000, 75: 48_000]
        var defaultDevice: UInt32? = 49

        // Explicit microphone pins to that device and ignores unrelated default changes.
        let explicit = CoreAudioInputBackend.resolveDevice(
            preferred: 75,
            inputChannels: { channelsByDevice[$0] ?? 0 },
            defaultDeviceID: { defaultDevice }
        )
        #expect(explicit == .resolved(deviceID: 75, followingDefault: false))

        defaultDevice = 99
        #expect(!CoreAudioInputBackend.shouldRebuild(
            change: .defaultInputChanged,
            boundDeviceID: 75, followingDefault: false,
            boundSampleRate: 48_000, boundChannels: 2,
            isAlive: { aliveByDevice[$0] ?? false },
            inputChannels: { channelsByDevice[$0] ?? 0 },
            nominalSampleRate: { rateByDevice[$0] },
            defaultDeviceID: { defaultDevice }
        ))

        // Sample rate change or unplug on the pinned device triggers a rebuild.
        rateByDevice[75] = 44_100
        #expect(CoreAudioInputBackend.shouldRebuild(
            change: .sampleRateChanged,
            boundDeviceID: 75, followingDefault: false,
            boundSampleRate: 48_000, boundChannels: 2,
            isAlive: { aliveByDevice[$0] ?? false },
            inputChannels: { channelsByDevice[$0] ?? 0 },
            nominalSampleRate: { rateByDevice[$0] },
            defaultDeviceID: { defaultDevice }
        ))

        aliveByDevice[75] = false
        #expect(CoreAudioInputBackend.shouldRebuild(
            change: .deviceAliveChanged,
            boundDeviceID: 75, followingDefault: false,
            boundSampleRate: 48_000, boundChannels: 2,
            isAlive: { aliveByDevice[$0] ?? false },
            inputChannels: { channelsByDevice[$0] ?? 0 },
            nominalSampleRate: { rateByDevice[$0] },
            defaultDeviceID: { defaultDevice }
        ))

        // System default (nil) and vanished explicit devices fall back to the default input.
        defaultDevice = 49
        #expect(CoreAudioInputBackend.resolveDevice(
            preferred: nil,
            inputChannels: { channelsByDevice[$0] ?? 0 },
            defaultDeviceID: { defaultDevice }
        ) == .resolved(deviceID: 49, followingDefault: true))

        channelsByDevice[75] = 0
        #expect(CoreAudioInputBackend.resolveDevice(
            preferred: 75,
            inputChannels: { channelsByDevice[$0] ?? 0 },
            defaultDeviceID: { defaultDevice }
        ) == .resolved(deviceID: 49, followingDefault: true))

        // Following default rebuilds only when the system default input actually changes.
        #expect(!CoreAudioInputBackend.shouldRebuild(
            change: .defaultInputChanged,
            boundDeviceID: 49, followingDefault: true,
            boundSampleRate: 16_000, boundChannels: 1,
            isAlive: { aliveByDevice[$0] ?? false },
            inputChannels: { channelsByDevice[$0] ?? 0 },
            nominalSampleRate: { rateByDevice[$0] },
            defaultDeviceID: { defaultDevice }
        ))
        defaultDevice = 88
        #expect(CoreAudioInputBackend.shouldRebuild(
            change: .defaultInputChanged,
            boundDeviceID: 49, followingDefault: true,
            boundSampleRate: 16_000, boundChannels: 1,
            isAlive: { aliveByDevice[$0] ?? false },
            inputChannels: { channelsByDevice[$0] ?? 0 },
            nominalSampleRate: { rateByDevice[$0] },
            defaultDeviceID: { defaultDevice }
        ))

        // Multi-channel inputs (>2 ch) receive a discrete channel layout so PCMConverter produces audio.
        let quad = try #require(CoreAudioInputBackend.makeClientFormat(sampleRate: 48_000, channels: 4, preferredLayout: nil))
        #expect(quad.channelCount == 4 && quad.sampleRate == 48_000)
        #expect(PCMConverter(from: quad) != nil)

        let stereo = try #require(CoreAudioInputBackend.makeClientFormat(sampleRate: 48_000, channels: 2, preferredLayout: nil))
        #expect(stereo.channelCount == 2 && stereo.sampleRate == 48_000)
        #expect(PCMConverter(from: stereo) != nil)
    }

    @Test func halPropertyListenerUnregistersCleanlyAndReleasesBackendAndQueue() {
        weak var weakBackend: CoreAudioInputBackend?
        weak var weakQueue: DispatchQueue?
        autoreleasepool {
            let queue = DispatchQueue(label: "test.hal.listener.release")
            let backend = CoreAudioInputBackend(listenerQueue: queue)
            weakQueue = queue
            weakBackend = backend
            let registered = backend.registerHALListener(
                objectID: AudioObjectID(kAudioObjectSystemObject),
                address: AudioObjectPropertyAddress(
                    mSelector: kAudioHardwarePropertyDefaultInputDevice,
                    mScope: kAudioObjectPropertyScopeGlobal,
                    mElement: kAudioObjectPropertyElementMain
                ),
                change: .defaultInputChanged,
                token: 0
            )
            #expect(registered)
            backend.removeRouteListeners()
        }
        #expect(weakBackend == nil)
        #expect(weakQueue == nil)
    }

    @Test func halListenerRemovalFailureRetainsContextAndRetriesOnNextRemoval() {
        var registeredTokens: [AnyObject] = []
        var removeAttempts = 0
        var failFirstRemove = true
        weak var weakBackend: CoreAudioInputBackend?
        weak var weakQueue: DispatchQueue?

        autoreleasepool {
            let queue = DispatchQueue(label: "test.hal.listener.retry")
            let backend = CoreAudioInputBackend(
                addPropertyListener: { _, _, _, _ in
                    let token = NSObject()
                    registeredTokens.append(token)
                    return (noErr, token)
                },
                removePropertyListener: { _, _, _, token in
                    removeAttempts += 1
                    if failFirstRemove {
                        failFirstRemove = false
                        return kAudioHardwareUnspecifiedError
                    }
                    registeredTokens.removeAll { $0 === token }
                    return noErr
                },
                listenerQueue: queue
            )
            weakBackend = backend
            weakQueue = queue
            let addr = AudioObjectPropertyAddress(
                mSelector: kAudioHardwarePropertyDefaultInputDevice,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            )
            #expect(backend.registerHALListener(objectID: AudioObjectID(kAudioObjectSystemObject),
                                                address: addr, change: .defaultInputChanged, token: 0))
            // First removal fails: listener token must stay retained and queued for retry.
            backend.removeRouteListeners()
            #expect(removeAttempts == 1 && registeredTokens.count == 1)
            // Retry succeeds: exact same token identity is removed and backend/queue release cleanly.
            backend.removeRouteListeners()
            #expect(removeAttempts == 2 && registeredTokens.isEmpty)
        }
        #expect(weakBackend == nil)
        #expect(weakQueue == nil)
    }
}
