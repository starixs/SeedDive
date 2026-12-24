import Foundation
import Testing
@testable import FreefallClient
import FreefallCore

final class LocalMic: MicrophoneStreaming {
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var deviceID: UInt32?
    var starts = 0
    var stops = 0
    func start() throws { starts += 1 }
    func stop() { stops += 1 }
}

@MainActor
@Suite final class LocalTestCaptureTests {
    let mic = LocalMic()
    var sources: [ScreenCapturer] = []
    var events: [String] = []
    let issues = AsyncStream<String>.makeStream()
    var config = SessionConfig()
    lazy var capture: LocalTestCapture = {
        let c = LocalTestCapture(onPCM: { [weak self] data in
            MainActor.assumeIsolated { self?.events.append("pcm\(data.count)") }
        }, onFrame: { [weak self] frame in
            MainActor.assumeIsolated { self?.events.append("frame\(frame.display.id)") }
        }, onIssue: { [weak self] issue in
            MainActor.assumeIsolated {
                self?.events.append(issue)
                self?.issues.continuation.yield(issue)
            }
        })
        c.mic = mic
        c.resolveDevice = { $0 ?? 42 }
        c.screens = { LinkedDisplayTests.layout.geometries }
        c.begin = { [weak self] in self?.sources.append($0) }
        return c
    }()

    init() { config.sharedDisplayID = 7 }

    func drain() async {
        await withCheckedContinuation { done in DispatchQueue.main.async { done.resume() } }
    }

    @Test func manualOnlyAndLateCallbacks() async throws {
        await capture.changeScope(config)
        #expect(mic.starts == 0 && sources.isEmpty)
        try await capture.start(config: config, deviceID: 42)
        try await capture.start(config: config, deviceID: nil)
        #expect(mic.starts == 1 && mic.deviceID == 42 && sources.count == 1)
        let old = try #require(sources.first)
        let pcm = try #require(mic.onChunk)
        old.onFrame(LinkedDisplayTests.frame(7))
        await drain()
        old.onFrame(LinkedDisplayTests.frame(7))
        capture.pauseFrames()
        pcm(Data([1]))
        await drain()
        #expect(old.stopped && events == ["frame7", "pcm1"])
        config.sharedDisplayID = 3
        await capture.changeScope(config)
        old.onFrame(LinkedDisplayTests.frame(7))
        let next = try #require(sources.last)
        next.onFrame(LinkedDisplayTests.frame(3))
        await drain()
        capture.stop()
        capture.stop()
        pcm(Data())
        next.onFrame(LinkedDisplayTests.frame(3))
        next.onError?("late")
        await drain()
        #expect(events == ["frame7", "pcm1", "frame3"])
        #expect(next.stopped && mic.stops == 1)
    }

    @Test func refusesBroaderScopes() async throws {
        config.captureMode = .app
        config.targetApp = "  "
        await #expect(throws: (any Error).self) { try await capture.start(config: config, deviceID: nil) }
        config.captureMode = .screen
        config.linkedDisplays = LinkedDisplayTests.selection
        await #expect(throws: (any Error).self) { try await capture.start(config: config, deviceID: nil) }
        #expect(sources.isEmpty && mic.starts == 0)
        config.captureEnabled = false
        try await capture.start(config: config, deviceID: nil)
        mic.onChunk?(Data())
        await drain()
        #expect(sources.isEmpty && events == ["pcm0"])
        capture.stop()
    }

    @Test func stopAndSwitchDuringStartup() async throws {
        var pending: CheckedContinuation<Void, Never>?
        let (started, signal) = AsyncStream<Void>.makeStream()
        var iterator = started.makeAsyncIterator()
        capture.begin = { [weak self] source in
            self?.sources.append(source)
            await withCheckedContinuation { pending = $0; signal.yield() }
        }
        let first = Task { try await capture.start(config: config, deviceID: nil) }
        _ = await iterator.next()
        config.sharedDisplayID = 3
        let old = pending
        let second = Task { await capture.changeScope(config) }
        _ = await iterator.next()
        old?.resume()
        try await first.value
        #expect(sources[0].stopped && !sources[1].stopped && mic.stops == 0)
        capture.stop()
        pending?.resume()
        await second.value
        sources[1].onFrame(LinkedDisplayTests.frame(3))
        await drain()
        #expect(sources[1].stopped && mic.stops == 1 && events.isEmpty)
    }

    @Test func missingPCMRestartsOnceAndRejectsOldTap() async throws {
        config.captureEnabled = false
        try await capture.start(config: config, deviceID: 42)
        let old = try #require(mic.onChunk)
        capture.checkAudio(now: 100)
        old(Data([1]))
        mic.onChunk?(Data([2, 3]))
        await drain()
        capture.checkAudio(now: 200)
        #expect(mic.starts == 2 && mic.stops == 1 && mic.deviceID == 42)
        #expect(events.filter { $0.hasPrefix("pcm") } == ["pcm2"])
        capture.stop()
    }

    @Test func startupFailureReleasesBothSources() async throws {
        capture.begin = { [weak self] in
            self?.sources.append($0)
            throw ScreenCaptureInterruption.permission
        }
        await #expect(throws: ScreenCaptureInterruption.permission) {
            try await capture.start(config: config, deviceID: 42)
        }
        #expect(mic.stops == 1 && sources.first?.stopped == true)
        capture.stop()
        #expect(mic.stops == 1)
    }

    @Test func wrongScreenPausesFramesOnly() async throws {
        try await capture.start(config: config, deviceID: nil)
        let source = try #require(sources.first)
        source.onFrame(LinkedDisplayTests.frame(3))
        mic.onChunk?(Data())
        await drain()
        #expect(source.stopped && events.count == 2 && events.contains("pcm0"))
        #expect(!events.contains("frame3"))
        capture.stop()
    }

    @Test func privateRecoveryRequiresOriginalInstance() async throws {
        var iterator = issues.stream.makeAsyncIterator()
        config.captureMode = .app
        config.targetApp = "Example"
        try await capture.start(config: config, deviceID: nil)
        let first = try #require(sources.first)
        #expect(first.options.mode == .app && first.options.targetApp == "Example")
        let process = ProcessIdentity(pid: 15, startSec: 2, startUsec: 3)
        first.bound = process
        first.onStop?(CancellationError())
        _ = await iterator.next()
        let next = try #require(sources.last)
        #expect(next.options.requiredProcess == process && next.options.targetApp == "15")
        next.onStop?(ScreenCaptureInterruption.stopped)
        _ = await iterator.next()
        #expect(next.stopped && sources.count == 2)
        capture.stop()
    }

    @Test func interruptionIsBoundedAndPinned() async throws {
        var iterator = issues.stream.makeAsyncIterator()
        try await capture.start(config: config, deviceID: nil)
        let first = try #require(sources.first)
        first.onStop?(CancellationError())
        first.onStop?(CancellationError())
        _ = await iterator.next()
        let second = try #require(sources.last)
        #expect(first.stopped && sources.count == 2 && second.options.displayID == 7)
        second.onStop?(CancellationError())
        _ = await iterator.next()
        #expect(second.stopped && sources.count == 2 && !events.isEmpty)
        capture.stop()
    }
}

extension LocalTestCaptureTests {
    @Test func pcmAdmittedBeforeMainQueueDrains() async throws {
        let (packets, sink) = AsyncStream<Int>.makeStream()
        let recorder = LocalTestCapture(onPCM: { sink.yield($0.count) }, onFrame: { _ in },
                                        onIssue: { _ in Issue.record("unexpected issue") })
        recorder.mic = mic
        recorder.resolveDevice = { $0 }
        config.captureEnabled = false
        try await recorder.start(config: config, deviceID: 42)
        let send = try #require(mic.onChunk)
        let batch = DispatchWorkItem {
            for count in 1...8 { send(Data(count: count)) }
        }
        DispatchQueue.global().async(execute: batch)
        #expect(batch.wait(timeout: .now() + 2) == .success)
        recorder.stop()
        send(Data(count: 9))
        await drain()
        sink.finish()
        var counts = [Int]()
        for await count in packets { counts.append(count) }
        #expect(counts == Array(1...8))
    }
}
