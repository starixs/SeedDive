import AVFoundation
import CoreGraphics
import Foundation
import os
import ScreenCaptureKit
import Security
import Testing
@testable import FreefallClient
@testable import FreefallCore

// MARK: - Test Doubles

private final class FlakyAudioBackend: AudioInputBackend {
    private let lock = NSLock()
    var permission: AVAuthorizationStatus = .authorized
    var hasDevice = true
    var currentFormat: AVAudioFormat
    var startFailuresRemaining = 0
    var zeroSampleRateCount = 0
    var startCount = 0
    var stopCount = 0
    var removeTapCount = 0
    var tapHandler: ((AVAudioPCMBuffer) -> Void)?
    var onConfigurationChange: (() -> Void)?
    var onStopHook: (() -> Void)?
    var onSelectDeviceHook: (() -> Void)?
    var onBeforeStartHook: (() -> Void)?

    init(rate: Double = 48_000) {
        self.currentFormat = AVAudioFormat(standardFormatWithSampleRate: rate, channels: 1)!
    }

    func requestAccess() {}
    func hasInputDevice(_ deviceID: UInt32?) -> Bool { lock.withLock { hasDevice } }
    func selectDevice(_ deviceID: UInt32?) {
        let hook = lock.withLock { onSelectDeviceHook }
        hook?()
    }
    func tapFormat() -> AVAudioFormat {
        lock.withLock {
            if zeroSampleRateCount > 0 {
                zeroSampleRateCount -= 1
                // Construct a 0 Hz format description to simulate Bluetooth A2DP<->HFP transition
                var asbd = AudioStreamBasicDescription(
                    mSampleRate: 0,
                    mFormatID: kAudioFormatLinearPCM,
                    mFormatFlags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked,
                    mBytesPerPacket: 4,
                    mFramesPerPacket: 1,
                    mBytesPerFrame: 4,
                    mChannelsPerFrame: 1,
                    mBitsPerChannel: 32,
                    mReserved: 0
                )
                return AVAudioFormat(streamDescription: &asbd) ?? currentFormat
            }
            return currentFormat
        }
    }
    func installTap(format: AVAudioFormat, handler: @escaping (AVAudioPCMBuffer) -> Void) throws {
        lock.withLock { tapHandler = handler }
    }
    func start() throws {
        let before = lock.withLock { onBeforeStartHook }
        before?()
        try lock.withLock {
            startCount += 1
            if startFailuresRemaining > 0 {
                startFailuresRemaining -= 1
                throw NSError(domain: NSOSStatusErrorDomain, code: -10875, userInfo: [
                    NSLocalizedDescriptionKey: "transient HFP start failure"
                ])
            }
        }
    }
    func stop() {
        let hook = lock.withLock { () -> (() -> Void)? in
            stopCount += 1
            return onStopHook
        }
        hook?()
    }
    func removeTap() { lock.withLock { removeTapCount += 1; tapHandler = nil } }
}

private final class FakeVoiceBackend: VoicePlaybackBackend {
    var isRunning = false
    var onConfigurationChange: (() -> Void)?
    var observeStartCount = 0
    var observeStopCount = 0
    var reconnectCount = 0
    var scheduledCount = 0
    var flushCount = 0
    var stopCount = 0
    var failReconnect = false
    var failSchedule = false

    func startObservingConfigurationChanges() { observeStartCount += 1 }
    func stopObservingConfigurationChanges() { observeStopCount += 1 }
    func reconnectAndStart(format: AVAudioFormat) throws {
        reconnectCount += 1
        if failReconnect {
            isRunning = false
            throw NSError(domain: "VoiceTest", code: 42, userInfo: [
                NSLocalizedDescriptionKey: "engine start failed token=secret_voice_tok"
            ])
        }
        isRunning = true
    }
    func schedule(_ buffer: AVAudioPCMBuffer) throws {
        if failSchedule {
            throw NSError(domain: "VoiceTest", code: 43, userInfo: [
                NSLocalizedDescriptionKey: "schedule failed"
            ])
        }
        scheduledCount += 1
    }
    func flush() throws { flushCount += 1 }
    func stop() throws {
        stopCount += 1
        isRunning = false
        stopObservingConfigurationChanges()
    }
}

private func makeToneBuffer(format: AVAudioFormat, seconds: Double = 0.05) throws -> AVAudioPCMBuffer {
    let frames = AVAudioFrameCount(format.sampleRate * seconds)
    let buf = try #require(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames))
    buf.frameLength = frames
    let data = try #require(buf.floatChannelData)
    for i in 0..<Int(frames) {
        data[0][i] = 0.2 * sin(2 * .pi * 440 * Float(i) / Float(format.sampleRate))
    }
    return buf
}

private func tempLogStore(_ prefix: String) throws -> (URL, ClientLogStore) {
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent("\(prefix)-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    let store = ClientLogStore(logURL: dir.appendingPathComponent("client.log"), mirrorToOSLog: false)
    return (dir, store)
}

@Suite struct Wave23ClientHardeningTests {
    // MARK: - 1. Audio route change debounce + exponential backoff retry + stop cancellation + VoicePlayer

    @Test func micStreamerDebouncesBurstAndRecoversBluetoothHFPWithExponentialBackoff() throws {
        let (dir, logStore) = try tempLogStore("mic-bt")
        defer { try? FileManager.default.removeItem(at: dir) }

        let backend = FlakyAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        mic.logger = logStore
        mic.routeChangeDebounceDelay = 0.18
        mic.routeChangeRetryBaseDelay = 0.2
        mic.maxRouteChangeRetries = 4

        var scheduled: [(TimeInterval, DispatchWorkItem)] = []
        let schedLock = NSLock()
        mic.scheduleRecovery = { delay, work in
            schedLock.withLock { scheduled.append((delay, work)) }
        }

        var chunks: [Data] = []
        let chunkLock = NSLock()
        mic.onChunk = { d in chunkLock.withLock { chunks.append(d) } }

        try mic.start()
        #expect(mic.running && mic.wantRunning)

        // Simulate Bluetooth A2DP<->HFP transition: 2 transient failures (0 Hz then start error), succeeds on 3rd try.
        backend.currentFormat = AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1)!
        backend.zeroSampleRateCount = 1
        backend.startFailuresRemaining = 1

        // Burst of 3 configuration change notifications coalesces into 1 debounced work item
        backend.onConfigurationChange?()
        backend.onConfigurationChange?()
        backend.onConfigurationChange?()

        let burstItems = schedLock.withLock { () -> [(TimeInterval, DispatchWorkItem)] in
            let copy = scheduled
            scheduled.removeAll()
            return copy
        }
        #expect(burstItems.count == 3)
        #expect(burstItems[0].1.isCancelled && burstItems[1].1.isCancelled && !burstItems[2].1.isCancelled)
        #expect(abs(burstItems[2].0 - 0.18) < 0.001)

        // Fire debounced attempt 0 -> fails with 0 Hz -> schedules retry 1 at 0.2s
        burstItems[2].1.perform()
        #expect(!mic.running && mic.wantRunning)
        let retry1 = try #require(schedLock.withLock { scheduled.popLast() })
        #expect(abs(retry1.0 - 0.2) < 0.001)

        // Fire retry 1 -> fails with start error -> schedules retry 2 at 0.4s
        retry1.1.perform()
        #expect(!mic.running && mic.wantRunning)
        let retry2 = try #require(schedLock.withLock { scheduled.popLast() })
        #expect(abs(retry2.0 - 0.4) < 0.001)

        // Fire retry 2 -> recovers cleanly at 16 kHz!
        retry2.1.perform()
        #expect(mic.running && mic.wantRunning)

        // Fresh audio flows after recovery
        backend.tapHandler?(try makeToneBuffer(format: backend.currentFormat))
        mic.stop()
        #expect(!mic.running && !mic.wantRunning)
        #expect(chunkLock.withLock { !chunks.isEmpty })

        let logs = logStore.readTail()
        #expect(logs.contains("audio input configuration changed"))
        #expect(logs.contains("audio input rebuilt after route change"))
    }

    @Test func micStreamerStopCancelsPendingRetryAndPreventsResurrection() throws {
        let backend = FlakyAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        var scheduled: [DispatchWorkItem] = []
        mic.scheduleRecovery = { _, work in scheduled.append(work) }

        try mic.start()
        backend.startFailuresRemaining = 5
        mic.handleConfigurationChange()
        #expect(!mic.running && mic.wantRunning)
        #expect(scheduled.count == 1)

        mic.stop()
        #expect(!mic.wantRunning)
        #expect(scheduled[0].isCancelled)
        scheduled[0].perform()
        #expect(!mic.running && !mic.wantRunning)
    }

    @Test func micStreamerPropertyAccessAndOldRecordingAreThreadSafeAndSerialized() throws {
        let backend = FlakyAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        let inCallback = OSAllocatedUnfairLock(initialState: false)
        var overlapDetected = false
        let overlapLock = NSLock()
        var totalChunks = 0

        mic.onChunk = { _ in
            let alreadyIn = inCallback.withLock { flag -> Bool in
                if flag { return true }
                flag = true
                return false
            }
            if alreadyIn { overlapLock.withLock { overlapDetected = true } }
            usleep(1000)
            inCallback.withLock { $0 = false }
            overlapLock.withLock { totalChunks += 1 }
        }
        try mic.start()
        let oldHandler = try #require(backend.tapHandler)
        let buf = try makeToneBuffer(format: backend.currentFormat)

        // Concurrent mutations to deviceID/onLevel while emitting audio and triggering route change
        let group = DispatchGroup()
        group.enter()
        DispatchQueue.global().async {
            for i in 0..<20 {
                mic.deviceID = UInt32(i)
                mic.onLevel = { _ in }
            }
            group.leave()
        }
        oldHandler(buf)
        mic.handleConfigurationChange()
        let newHandler = try #require(backend.tapHandler)
        oldHandler(buf)
        newHandler(buf)
        group.wait()
        mic.stop()

        #expect(!overlapDetected)
        #expect(overlapLock.withLock { totalChunks } >= 1)
    }

    @Test func voicePlayerRecoversOnRouteChangeNotRunningAndLogsRedactedErrors() throws {
        let (dir, logStore) = try tempLogStore("voice-player")
        defer { try? FileManager.default.removeItem(at: dir) }

        let backend = FakeVoiceBackend()
        let player = VoicePlayer(backend: backend, logger: logStore)
        let pcm = Data(repeating: 12, count: 960)

        player.play(pcm)
        #expect(player.started && backend.reconnectCount == 1 && backend.scheduledCount == 1 && backend.observeStartCount == 1)

        // Route change notification resets `started` and next `play` reconnects cleanly
        backend.onConfigurationChange?()
        #expect(!player.started)
        player.play(pcm)
        #expect(player.started && backend.reconnectCount == 2 && backend.scheduledCount == 2)

        // Engine stopped externally (`!isRunning`) -> detected and reconnected automatically
        backend.isRunning = false
        player.play(pcm)
        #expect(player.started && backend.reconnectCount == 3 && backend.scheduledCount == 3)

        // Start failure logs redacted diagnostic instead of silently swallowing
        backend.isRunning = false
        backend.failReconnect = true
        player.play(pcm)
        #expect(!player.started)
        let logs = logStore.readTail()
        #expect(logs.contains("voice player start failed"))
        #expect(!logs.contains("secret_voice_tok"))

        // stop() unregisters observer even when not started, and stops running engine even if started == false
        backend.failReconnect = false
        backend.isRunning = true
        backend.onConfigurationChange?()  // resets `started = false` while `backend.isRunning` remains true
        #expect(!player.started)
        let stopBefore = backend.stopCount
        let stopObsBefore = backend.observeStopCount
        player.stop()
        #expect(backend.stopCount == stopBefore + 1)
        #expect(backend.observeStopCount == stopObsBefore + 1)
    }

    @Test func micStreamerDoesNotSelfTriggerLoopOnStopOrSelectDeviceConfigChange() throws {
        let backend = FlakyAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        var now: TimeInterval = 100.0
        mic.clockNow = { now }
        mic.selfNotificationQuietWindow = 0.25

        var scheduled: [DispatchWorkItem] = []
        let schedLock = NSLock()
        mic.scheduleRecovery = { _, work in
            schedLock.withLock { scheduled.append(work) }
        }

        // Simulate CoreAudio emitting `.AVAudioEngineConfigurationChange` both synchronously
        // during `stop()`/`selectDevice()` AND asynchronously just after rebuild finishes.
        let asyncNotifDone = DispatchSemaphore(value: 0)
        backend.onStopHook = { [weak backend] in
            backend?.onConfigurationChange?()
        }
        backend.onSelectDeviceHook = { [weak backend] in
            backend?.onConfigurationChange?()
            DispatchQueue.global(qos: .userInitiated).async {
                backend?.onConfigurationChange?()
                asyncNotifDone.signal()
            }
        }

        try mic.start()
        #expect(mic.running && backend.startCount == 1)
        _ = asyncNotifDone.wait(timeout: .now() + 1.0)
        schedLock.withLock { scheduled.removeAll() }

        // Real Bluetooth HFP switch to 16 kHz -> rebuilds once and does NOT self-teardown or loop.
        backend.currentFormat = AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1)!
        now += 1.0
        mic.handleConfigurationChange()
        _ = asyncNotifDone.wait(timeout: .now() + 1.0)

        #expect(mic.running && mic.wantRunning)
        #expect(backend.startCount == 2)
        // Neither synchronous nor trailing async self-notifications should have scheduled another rebuild!
        #expect(schedLock.withLock { scheduled.isEmpty })

        // However, a genuine second format change (16 kHz -> 24 kHz) even inside the quiet window DOES schedule a rebuild.
        backend.currentFormat = AVAudioFormat(standardFormatWithSampleRate: 24_000, channels: 1)!
        backend.onConfigurationChange?()
        #expect(schedLock.withLock { scheduled.count == 1 })
        mic.stop()
    }

    @Test func engineBackendSelectDeviceSkipsRedundantApplyUntilStopResetsIt() {
        var events: [String] = []
        let backend = AVAudioEngineInputBackend(
            inputChannels: { $0 == 75 ? 1 : 0 },
            defaultDeviceID: { 49 },
            applyDevice: { events.append("apply:\($0)") },
            stopEngine: { events.append("stop") },
            resetEngine: { events.append("reset") }
        )
        backend.selectDevice(75)
        #expect(events == ["reset", "apply:75"])
        events.removeAll()

        // Selecting the already-applied device is a no-op (no redundant AUHAL AudioUnitSetProperty).
        backend.selectDevice(75)
        #expect(events.isEmpty)

        // After stop() resets appliedDeviceID, selecting 75 re-applies cleanly.
        backend.stop()
        #expect(events == ["stop", "reset"])
        events.removeAll()
        backend.selectDevice(75)
        #expect(events == ["reset", "apply:75"])
    }

    @Test func micStreamerStopRacingRecoverConfigurationNeverEmitsPostStopAudio() throws {
        let backend = FlakyAudioBackend(rate: 48_000)
        let mic = MicStreamer(backend: backend)
        let chunkLock = NSLock()
        var stopped = false
        var chunksAfterStop = 0
        mic.onChunk = { _ in
            chunkLock.withLock {
                if stopped { chunksAfterStop += 1 }
            }
        }
        try mic.start()
        let earlyBuf = try makeToneBuffer(format: backend.currentFormat)

        // Emit an early buffer right before `backend.start()` returns during rebuild,
        // while another thread calls `mic.stop()` concurrently.
        let enteredStart = DispatchSemaphore(value: 0)
        let releaseStart = DispatchSemaphore(value: 0)
        backend.onBeforeStartHook = { [weak backend] in
            backend?.tapHandler?(earlyBuf)
            enteredStart.signal()
            _ = releaseStart.wait(timeout: .now() + 2.0)
        }

        let rebuildDone = DispatchSemaphore(value: 0)
        DispatchQueue.global(qos: .userInitiated).async {
            mic.handleConfigurationChange()
            rebuildDone.signal()
        }
        #expect(enteredStart.wait(timeout: .now() + 2.0) == .success)

        let stopDone = DispatchSemaphore(value: 0)
        DispatchQueue.global(qos: .userInitiated).async {
            mic.stop()
            chunkLock.withLock { stopped = true }
            stopDone.signal()
        }
        Thread.sleep(forTimeInterval: 0.03)
        releaseStart.signal()

        #expect(rebuildDone.wait(timeout: .now() + 2.0) == .success)
        #expect(stopDone.wait(timeout: .now() + 2.0) == .success)
        #expect(!mic.running && !mic.wantRunning)
        #expect(chunkLock.withLock { chunksAfterStop == 0 })
    }

    // MARK: - 2. Capture.swift post-stop guard + SCScreenshotManager error logging

    @Test func screenCapturerIgnoresProcessAfterStopAndLogsSnapshotErrors() throws {
        let (dir, logStore) = try tempLogStore("capture-err")
        defer { try? FileManager.default.removeItem(at: dir) }

        var emitted = 0
        var stoppedWith: Error?
        let cap = ScreenCapturer(options: CaptureOptions(), clock: SessionClock()) { _ in
            emitted += 1
        }
        cap.captureLogger = logStore
        cap.onStop = { err in stoppedWith = err }

        // Non-permission snapshot error logs without triggering streamStopped
        let transient = NSError(domain: "TestCapture", code: 500, userInfo: nil)
        cap.handleSnapshotError(transient)
        #expect(stoppedWith == nil)

        // Permission error distinguishes interruption and notifies streamStopped
        let declined = NSError(domain: SCStreamErrorDomain, code: SCStreamError.userDeclined.rawValue, userInfo: nil)
        cap.handleSnapshotError(declined)
        #expect(stoppedWith != nil)

        // Stop must suppress any trailing process() work
        cap.stop()
        var pb: CVPixelBuffer?
        CVPixelBufferCreate(kCFAllocatorDefault, 64, 64, kCVPixelFormatType_32BGRA, nil, &pb)
        if let pb {
            cap.process(pb, status: .complete, displayTime: nil, captured: 1.0)
        }
        #expect(emitted == 0)

        let logs = logStore.readTail()
        #expect(logs.contains("screenshot capture failed"))
        #expect(logs.contains("screenshot capture interrupted"))
    }

    // MARK: - 3. Executor cancel()+releaseAll() anti-stuck-key lock & cancelable wait

    @Test func executorCancelPreventsLateKeyDownAndAbortsLongWaitPromptly() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster)

        // Cancelable `.wait(ms: 2000)` exits well before 2s
        DispatchQueue.global(qos: .userInteractive).asyncAfter(deadline: .now() + .milliseconds(40)) {
            ex.cancel()
        }
        let t0 = Date()
        let waitResult = ex.execute(.wait(ms: 2000), mapping: nil)
        let elapsed = Date().timeIntervalSince(t0)
        #expect(!waitResult.ok && waitResult.error == "stale_context")
        #expect(elapsed < 0.5, "cancelable wait should abort quickly (took \(elapsed)s)")

        // Concurrent cancel + releaseAll against rapid keyDown/keyUp bursts leaves zero stuck keys
        for _ in 0..<25 {
            let raceEx = Executor(mode: .drive, poster: RecordingPoster())
            let group = DispatchGroup()
            group.enter()
            DispatchQueue.global(qos: .userInteractive).async {
                _ = raceEx.execute(.hold(key: "shift"), mapping: nil)
                _ = raceEx.execute(.press(keys: ["a"]), mapping: nil)
                group.leave()
            }
            raceEx.cancel()
            _ = raceEx.releaseAll()
            group.wait()
            // After final releaseAll following cancel, no key/button may remain held
            _ = raceEx.releaseAll()
            #expect(raceEx.held.isEmpty)
        }
    }

    // MARK: - 4. ClientSession fail-closed evicted frame_seq, sendFrame backpressure, cached island rect, boundSnapshot

    @Test @MainActor func clientSessionRejectsEvictedExplicitFrameSeqFailClosed() async throws {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.recordInputOnly = true
        cfg.captureEnabled = false
        cfg.inputTap = false
        let s = ClientSession(config: cfg)
        let poster = try #require(s.executor.poster as? RecordingPoster)
        let urlSession = URLSession(configuration: .ephemeral)
        defer { urlSession.invalidateAndCancel() }
        let socket = urlSession.webSocketTask(with: s.connection.url)
        s.connection.task = socket
        s.connection.urlSession(urlSession, webSocketTask: socket, didOpenWithProtocol: nil)
        s.connection.task = nil
        s.connection.mediaTap = { _ in }
        var results: [CommandResult] = []
        s.connection.sentTap = { env in
            if env.type == EventType.commandResults, let batch = try? env.payload(CommandResults.self) {
                results.append(contentsOf: batch.results)
            }
        }

        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 800, scale: 1)
        // Record 70 frames so frame_seq 1 is evicted from FrameHistory (capacity 64) and frames map (capacity 64)
        for seq in UInt32(1)...70 {
            s.sendFrame(CapturedFrame(jpeg: Data([0xFF, 0xD8]), seq: seq, ts: Double(seq), width: 1000, height: 800, display: display))
        }
        #expect(s.connection.sentFrames == 70)

        // Command citing evicted frame_seq=1 MUST fail closed with stale_target (never fall back to latest)
        let cmd = Envelope(type: EventType.commands, ts: 70.1, data: [
            "cmds": .array([
                .object([
                    "cmd_id": "c-evicted",
                    "mode": "drive",
                    "frame_seq": 1,
                    "line": "click 500 400",
                ]),
            ]),
        ])
        s.handle(cmd)
        try? await Task.sleep(nanoseconds: 80_000_000)

        let res = results.first { $0.cmd_id == "c-evicted" }
        #expect(res != nil && res?.ok == false && res?.error == "stale_target")
        #expect(poster.log.isEmpty)
        s.close()
    }

    @Test @MainActor func clientSessionSendFrameSkipsMetaAndRecordWhenConnectionDropsFrame() {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = false
        cfg.inputTap = false
        let s = ClientSession(config: cfg)
        // Leave `task == nil` and `mediaTap == nil` so `connection.send(media:)` returns false
        var metas = 0
        s.connection.sentTap = { env in
            if env.type == EventType.mediaFrameMeta { metas += 1 }
        }
        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 800, scale: 1)
        s.sendFrame(CapturedFrame(jpeg: Data([0xFF, 0xD8]), seq: 1, ts: 1.0, width: 1000, height: 800, display: display))
        #expect(s.connection.sentFrames == 0)
        #expect(metas == 0)
        #expect(s.frames[1] == nil)
        s.close()
    }

    @Test @MainActor func cachedIslandRectExemptsOwnIslandClicksWithoutWindowServerIPC() throws {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = false
        cfg.inputTap = false
        let s = ClientSession(config: cfg)
        defer {
            OwnWindows.setIslandFrame(nil)
            s.close()
        }

        // Convert an AppKit rect near top-center into Quartz coordinates via Displays.toQuartz
        let appKitRect = CGRect(x: 400, y: 820, width: 320, height: 60)
        let quartzRect = Displays.toQuartz(appKitRect, mainHeight: 900)
        #expect(quartzRect == CGRect(x: 400, y: 20, width: 320, height: 60))

        OwnWindows.setIslandFrame(quartzRect)
        #expect(OwnWindows.islandFrameSnapshot == quartzRect)

        // Start an active turn so drive-mode clicks outside the island trigger user takeover
        s.handle(Envelope(type: EventType.labelUpdated, ts: 1, data: ["label": "Working"]))
        try #require(s.acceptsTakeover)
        var nacks = 0
        s.connection.sentTap = { env in if env.type == EventType.inputNack { nacks += 1 } }

        // Click inside cached island rect -> ignored (no takeover!)
        s.handleTakeoverDecision(.interrupt, ObservedInput(kind: .mouseDown, keyCode: nil, userData: 0, time: 2.0, x: 500, y: 40), dispatchAsync: false)
        #expect(nacks == 0 && !s.stopped)

        // Click outside cached island rect -> immediate takeover!
        s.handleTakeoverDecision(.interrupt, ObservedInput(kind: .mouseDown, keyCode: nil, userData: 0, time: 2.1, x: 100, y: 500), dispatchAsync: false)
        #expect(nacks == 1)
    }

    @Test @MainActor func killAllPreventsPumpFromDispatchingNoFrameTsCommandsDuringSlowPostRelease() async throws {
        final class BlockingReleasePoster: EventPoster, @unchecked Sendable {
            let lock = NSLock()
            let allowKeyUpFinish = DispatchSemaphore(value: 0)
            var keyUpEntered = false
            var posted: [OSEvent] = []
            var blockKeyUp = false

            func post(_ e: OSEvent, to target: PostTarget) throws {
                let shouldBlock = lock.withLock { () -> Bool in
                    posted.append(e)
                    let block = blockKeyUp && e.kind == .keyUp
                    if block { keyUpEntered = true }
                    return block
                }
                if shouldBlock {
                    _ = allowKeyUpFinish.wait(timeout: .now() + 2.0)
                }
            }
        }

        let poster = BlockingReleasePoster()
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = false
        cfg.inputTap = false
        let s = ClientSession(config: cfg, overlay: nil, poster: poster)
        defer {
            poster.allowKeyUpFinish.signal()
            s.close()
        }
        let map = Mapping(shotW: 1000, shotH: 800, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 800, scale: 1))

        // Hold shift so `.killAll` has a real keyUp to post on `emergencyReleaseQueue`.
        _ = s.executor.execute(.hold(key: "shift"), mapping: map)
        try #require(s.executor.held.keys.contains("shift"))

        // Queue a non-frame_ts command (`hold control`) that would otherwise clear `executor.cancelled`.
        s.queue.append(WireCommand(cmdID: "late-no-ts", line: "hold control", mode: "drive"))
        poster.lock.withLock { poster.blockKeyUp = true }

        // Fire `.killAll` asynchronously (matching real `CGEventTap` callback path).
        s.handleTakeoverDecision(
            .killAll,
            ObservedInput(kind: .keyDown, keyCode: Keys.escapeKeyCode, userData: 0, time: 10.0),
            dispatchAsync: true
        )

        // Immediately after tap callback returns: held cleared, cancelled set, takeover fence armed!
        #expect(s.executor.held.isEmpty)
        #expect(s.hasPendingTakeoverStop)

        // Directly call `pump()` BEFORE main-thread `completeTakeoverOnMain` has even run:
        // it MUST NOT dispatch `"hold control"` or clear `executor.cancelled`!
        s.pump()
        #expect(s.inFlight == nil)
        #expect(s.executor.held.isEmpty)

        // Wait until `emergencyReleaseQueue` is actively blocked inside slow `postRelease`,
        // and verify main-thread cleanup (`stopped == true`, `queue.isEmpty`) still finishes promptly.
        let deadline = Date().addingTimeInterval(1.0)
        while (!s.stopped || !s.queue.isEmpty || !poster.lock.withLock { poster.keyUpEntered }) && Date() < deadline {
            try? await Task.sleep(nanoseconds: 10_000_000)
        }
        #expect(poster.lock.withLock { poster.keyUpEntered })
        #expect(s.stopped)
        #expect(s.queue.isEmpty)

        poster.allowKeyUpFinish.signal()
        try? await Task.sleep(nanoseconds: 30_000_000)

        let postedControlDown = poster.lock.withLock {
            poster.posted.contains { $0.kind == .keyDown && $0.key == "control" }
        }
        #expect(!postedControlDown, "no new keyDown may ever be posted after .killAll")
    }

    @Test func boundSnapshotIsThreadSafeAcrossConcurrentUpdates() {
        var cfg = SessionConfig()
        cfg.mode = .background
        cfg.captureEnabled = false
        cfg.inputTap = false
        let s = ClientSession(config: cfg)
        let id1 = ProcessIdentity(pid: 1001, startSec: 10, startUsec: 0)
        let id2 = ProcessIdentity(pid: 1002, startSec: 20, startUsec: 0)
        let cap1 = ScreenCapturer(options: CaptureOptions(), clock: SessionClock()) { _ in }
        cap1.bound = id1
        let cap2 = ScreenCapturer(options: CaptureOptions(), clock: SessionClock()) { _ in }
        cap2.bound = id2

        let group = DispatchGroup()
        for i in 0..<40 {
            group.enter()
            DispatchQueue.global().async {
                if i.isMultiple(of: 2) {
                    s.capturer = (i % 4 == 0) ? cap1 : cap2
                } else {
                    _ = s.boundSnapshot
                }
                group.leave()
            }
        }
        group.wait()
        s.capturer = cap2
        #expect(s.boundSnapshot == id2)
        s.close()
    }

    // MARK: - 5. InputTap disable telemetry

    @Test func userInputTapRecordsDisableReasonsCountsAndLogs() throws {
        let (dir, logStore) = try tempLogStore("input-tap")
        defer { try? FileManager.default.removeItem(at: dir) }

        let tap = UserInputTap(clock: SessionClock())
        tap.logger = logStore

        #expect(tap.handleTapDisabled(type: .tapDisabledByTimeout, reenable: { true }))
        #expect(!tap.handleTapDisabled(type: .tapDisabledByTimeout, reenable: { false }))
        #expect(tap.handleTapDisabled(type: .tapDisabledByUserInput, reenable: { true }))

        #expect(tap.timeoutDisableCount == 2)
        #expect(tap.userInputDisableCount == 1)
        #expect(tap.reenableFailureCount == 1)

        let logs = logStore.readTail()
        #expect(logs.contains("user input tap disabled reason=timeout reenabled=true"))
        #expect(logs.contains("user input tap disabled reason=timeout reenabled=false"))
        #expect(logs.contains("user input tap disabled reason=user_input reenabled=true"))
    }

    // MARK: - 6. KeychainWrite prefers SecItemUpdate & logs only OSStatus

    @Test func keychainSaveWithStatusPrefersUpdateAndLogsOnlyNumericStatus() throws {
        let (dir, logStore) = try tempLogStore("keychain-log")
        defer { try? FileManager.default.removeItem(at: dir) }

        let prevLogger = KeychainStore.logger
        KeychainStore.logger = logStore
        defer { KeychainStore.logger = prevLogger }

        var updates = 0
        var deletes = 0
        var inserts = 0
        // Existing item: SecItemUpdate succeeds -> neither delete nor insert called
        let r1 = KeychainWrite.saveWithStatus(
            update: { updates += 1; return errSecSuccess },
            delete: { deletes += 1; return errSecSuccess },
            insert: { inserts += 1; return errSecSuccess }
        )
        #expect(r1 == .init(ok: true, operation: "SecItemUpdate", status: errSecSuccess))
        #expect(updates == 1 && deletes == 0 && inserts == 0)

        // Missing item: SecItemUpdate returns errSecItemNotFound -> falls back directly to SecItemAdd
        let r2 = KeychainWrite.saveWithStatus(
            update: { updates += 1; return errSecItemNotFound },
            delete: { deletes += 1; return errSecSuccess },
            insert: { inserts += 1; return errSecSuccess }
        )
        #expect(r2 == .init(ok: true, operation: "SecItemAdd", status: errSecSuccess))
        #expect(updates == 2 && deletes == 0 && inserts == 1)

        // Legacy ACL / accessibility migration errors fall back to SecItemDelete + SecItemAdd
        for legacyStatus in [errSecAuthFailed, errSecInteractionNotAllowed, errSecParam] {
            let delBefore = deletes
            let insBefore = inserts
            let r = KeychainWrite.saveWithStatus(
                update: { updates += 1; return legacyStatus },
                delete: { deletes += 1; return errSecSuccess },
                insert: { inserts += 1; return errSecSuccess }
            )
            #expect(r == .init(ok: true, operation: "SecItemAddFallback", status: errSecSuccess))
            #expect(deletes == delBefore + 1 && inserts == insBefore + 1)
        }

        // If fallback delete itself fails, insert is NOT called and delete failure status is reported
        let delFailInsBefore = inserts
        let rDelFail = KeychainWrite.saveWithStatus(
            update: { updates += 1; return errSecAuthFailed },
            delete: { deletes += 1; return errSecUserCanceled },
            insert: { inserts += 1; return errSecSuccess }
        )
        #expect(rDelFail == .init(ok: false, operation: "SecItemDeleteFallback", status: errSecUserCanceled))
        #expect(inserts == delFailInsBefore)

        // Non-fallback update error (e.g. errSecIO): fails WITHOUT deleting existing entry
        let ioDelBefore = deletes
        let ioInsBefore = inserts
        let rIO = KeychainWrite.saveWithStatus(
            update: { updates += 1; return errSecIO },
            delete: { deletes += 1; return errSecSuccess },
            insert: { inserts += 1; return errSecSuccess }
        )
        #expect(rIO == .init(ok: false, operation: "SecItemUpdate", status: errSecIO))
        #expect(deletes == ioDelBefore && inserts == ioInsBefore)

        // recordStatus logs ONLY op + numeric status, never secret material
        KeychainStore.recordStatus(errSecAuthFailed, operation: "SecItemUpdateFallbackTrigger")
        #expect(KeychainStore.lastStatus == errSecAuthFailed)
        let logs = logStore.readTail()
        #expect(logs.contains("keychain op=SecItemUpdateFallbackTrigger status=\(errSecAuthFailed)"))
    }

    // MARK: - 7. BrainProcess non-blocking listening & stop() interrupts start() wait

    @Test func brainProcessStopCancelsStartWaitPromptlyAndListeningIsNonBlocking() throws {
        let (dir, logStore) = try tempLogStore("brain-cancel")
        defer { try? FileManager.default.removeItem(at: dir) }

        // Non-blocking listening check on an unused ephemeral port returns quickly
        let tListen = Date()
        let open = BrainProcess.listening(host: "127.0.0.1", port: 1, timeoutMs: 200)
        #expect(!open)
        #expect(Date().timeIntervalSince(tListen) < 0.5)

        // Launch a dummy script (`sleep 30`) that never listens on the target port,
        // and verify `stop()` aborts `start()` immediately instead of blocking for 25s.
        let fakePy = dir.appendingPathComponent("fake-python.sh")
        try "#!/bin/sh\nsleep 30\n".write(to: fakePy, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: fakePy.path)

        let bp = BrainProcess(edition: .openSource)
        bp.logger = logStore
        bp.logURL = dir.appendingPathComponent("brain.log")
        bp.install = BrainLaunch.Install(python: fakePy.path, root: dir.path)
        bp.startTimeout = 25

        let port = Int.random(in: 45000...55000)
        let done = DispatchSemaphore(value: 0)
        let outcomeLock = NSLock()
        var outcome: BrainProcess.Outcome?
        DispatchQueue.global(qos: .userInitiated).async {
            let r = bp.start(host: "127.0.0.1", port: port, providerSpec: "fake:demo", keys: [:])
            outcomeLock.withLock { outcome = r }
            done.signal()
        }
        Thread.sleep(forTimeInterval: 0.15)
        let tStop = Date()
        bp.stop()
        let waited = done.wait(timeout: .now() + 3.0)
        let elapsed = Date().timeIntervalSince(tStop)

        #expect(waited == .success)
        if case .failed = outcomeLock.withLock({ outcome }) {
            // expected cancelled/failed outcome
        } else {
            Issue.record("Expected failed/cancelled outcome from stopped start(), got \(String(describing: outcomeLock.withLock { outcome }))")
        }
        #expect(elapsed < 1.8, "stop() must interrupt start() polling immediately (took \(elapsed)s)")
        let logs = logStore.readTail()
        #expect(logs.contains("brain stop"))
    }

    // MARK: - 8. SecureFieldMask.PageLRU evicts only oldest 1 entry

    @Test func secureFieldMaskPageLRUEvictsOnlySingleOldestEntry() {
        var lru = SecureFieldMask.PageLRU<String>(capacity: 16)
        for i in 1...16 {
            lru.put(i, value: "p\(i)")
        }
        #expect(lru.count == 16)
        // Touch entry 1 so entry 2 becomes the oldest
        #expect(lru.get(1) == "p1")
        // Inserting entry 17 evicts ONLY entry 2, preserving the other 15 + new entry
        lru.put(17, value: "p17")
        #expect(lru.count == 16)
        #expect(lru.get(2) == nil)
        #expect(lru.get(1) == "p1")
        #expect(lru.get(17) == "p17")
        for i in 3...16 {
            #expect(lru.get(i) == "p\(i)")
        }
    }

    // MARK: - 9. LocalAXGuard covers drag (start + drop) and holdMouse

    @Test func localAXGuardReviewsDragAndHoldMouse() {
        #expect(LocalAXGuard.needsPointerReview(.drag(x1: 10, y1: 10, x2: 200, y2: 200)))
        #expect(LocalAXGuard.needsPointerReview(.holdMouse(button: .left)))
        #expect(LocalAXGuard.needsPointerReview(.click(x: 10, y: 10, button: .left, count: 1)))
        #expect(!LocalAXGuard.needsPointerReview(.move(x: 10, y: 10)))

        let mapping = Mapping(
            shotW: 1000,
            shotH: 800,
            display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1000, heightPt: 800, scale: 1)
        )

        // Executor blocks drag when drop target matches a high-risk keyword
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster)
        let guardObj = LocalAXGuard(
            reader: { pt in
                // Start point (10,10) is benign; drop point (200,200) is a Delete / Trash button!
                if pt.x > 150 {
                    return AXTargetSnapshot(role: "AXButton", title: "永久删除")
                }
                return AXTargetSnapshot(role: "AXStaticText", title: "report.pdf")
            },
            prompt: { _ in .cancelled("user_declined") }
        )
        ex.localAXGuard = guardObj
        let dragRes = ex.execute(.drag(x1: 10, y1: 10, x2: 200, y2: 200), mapping: mapping)
        #expect(!dragRes.ok && dragRes.error == "local_ax_guard_cancelled:user_declined")
        #expect(poster.log.isEmpty)

        // Executor blocks holdMouse when pointer sits on a high-risk button
        let holdGuard = LocalAXGuard(
            reader: { _ in AXTargetSnapshot(role: "AXButton", title: "确认支付") },
            prompt: { _ in .cancelled("user_declined") }
        )
        ex.localAXGuard = holdGuard
        ex.pointerLocation = { (300, 300) }
        let holdRes = ex.execute(.holdMouse(button: .left), mapping: mapping)
        #expect(!holdRes.ok && holdRes.error == "local_ax_guard_cancelled:user_declined")
        #expect(poster.log.isEmpty)
    }
}
