import Accelerate
import AudioToolbox
import AVFoundation
import Combine
import CoreAudio
import Foundation
import FreefallCore
import FreefallObjCBridge

/// Converts Objective-C `NSException` throws (such as AVFAudio's
/// `installTapOnBus:` on Macs without an audio input device) into Swift errors.
func tryObjC(_ body: () -> Void) throws {
    var error: NSError?
    guard FreefallTryObjC(body, &error) else {
        throw error ?? NSError(domain: "com.starixs.StarDive.ObjCException", code: 1)
    }
}

/// Converts any PCM buffer to 24 kHz mono 16-bit little-endian samples.
public final class PCMConverter {
    public static let outputFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 24_000, channels: 1, interleaved: true)!
    let converter: AVAudioConverter

    private static func isStandardStereo(_ format: AVAudioFormat) -> Bool {
        guard format.channelCount == 2 else { return false }
        guard let tag = format.channelLayout?.layoutTag else { return true }
        return tag == kAudioChannelLayoutTag_Stereo
            || tag == kAudioChannelLayoutTag_StereoHeadphones
    }

    public init?(from input: AVAudioFormat) {
        guard let c = AVAudioConverter(from: input, to: Self.outputFormat) else { return nil }
        // Core Audio only reliably downmixes standard stereo to mono; for
        // discrete, unknown, channel-description, quadraphonic, or other
        // multi-channel microphone layouts, AVAudioConverter outputs all zeros
        // unless channelMap selects an input channel explicitly.
        if input.channelCount > 1, !Self.isStandardStereo(input) {
            c.channelMap = [0]
        }
        converter = c
    }

    fileprivate func reset() { converter.reset() }

    public func convert(_ buffer: AVAudioPCMBuffer) -> [Int16] {
        let ratio = Self.outputFormat.sampleRate / buffer.format.sampleRate
        let capacity = AVAudioFrameCount(Double(buffer.frameLength) * ratio + 32)
        guard let out = AVAudioPCMBuffer(pcmFormat: Self.outputFormat, frameCapacity: capacity) else { return [] }
        var fed = false
        var err: NSError?
        converter.convert(to: out, error: &err) { _, status in
            if fed {
                status.pointee = .noDataNow
                return nil
            }
            fed = true
            status.pointee = .haveData
            return buffer
        }
        guard err == nil, let p = out.int16ChannelData else { return [] }
        return Array(UnsafeBufferPointer(start: p[0], count: Int(out.frameLength)))
    }
}

/// Collects samples and emits fixed-size chunks (default 20 ms at 24 kHz: 480 samples / 960 bytes).
public struct PCMChunker {
    public static let defaultChunkMs = 20
    public let samplesPerChunk: Int
    var pending: [Int16] = []

    public init(chunkMs: Int = defaultChunkMs, sampleRate: Int = 24_000) {
        precondition((20...40).contains(chunkMs), "chunks are 20-40 ms")
        samplesPerChunk = sampleRate * chunkMs / 1000
    }

    /// Little-endian PCM16 chunks ready to send.
    public mutating func push(_ samples: [Int16]) -> [Data] {
        pending += samples
        var out: [Data] = []
        while pending.count >= samplesPerChunk {
            let chunk = pending.prefix(samplesPerChunk)
            pending.removeFirst(samplesPerChunk)
            out.append(Self.littleEndian(Array(chunk)))
        }
        return out
    }

    public mutating func flush() -> Data? {
        guard !pending.isEmpty else { return nil }
        defer { pending.removeAll() }
        return Self.littleEndian(pending)
    }

    public static func littleEndian(_ s: [Int16]) -> Data {
        var d = Data(capacity: s.count * 2)
        for v in s {
            let u = UInt16(bitPattern: v)
            d.append(UInt8(u & 0xFF))
            d.append(UInt8(u >> 8))
        }
        return d
    }
}

/// RMS level in 0...1 (dBFS -50...0 mapped linearly), drives the listening rings.
public enum AudioLevel {
    public static func rms(_ s: [Int16]) -> Double {
        guard !s.isEmpty else { return 0 }
        var sum = 0.0
        for v in s { let f = Double(v) / 32768; sum += f * f }
        return (sum / Double(s.count)).squareRoot()
    }

    public static func level(_ s: [Int16]) -> Double {
        let r = rms(s)
        guard r > 0 else { return 0 }
        let db = 20 * log10(r)
        return min(1, max(0, (db + 50) / 50))
    }
}

/// Request access without opening an audio stream.
@MainActor
public final class MicrophonePermission: ObservableObject {
    @Published public private(set) var status: AVAuthorizationStatus
    @Published public private(set) var requesting = false
    private let readStatus: () -> AVAuthorizationStatus
    private let request: () async -> Bool

    public convenience init() {
        self.init(readStatus: { MicStreamer.permission },
                  request: { await AVCaptureDevice.requestAccess(for: .audio) })
    }

    init(readStatus: @escaping () -> AVAuthorizationStatus, request: @escaping () async -> Bool) {
        self.readStatus = readStatus
        self.request = request
        status = readStatus()
    }

    public func refresh() {
        let current = readStatus()
        if current != status { status = current }
    }

    public func resolve(openSettings: () -> Void) async {
        guard !requesting else { return }
        refresh()
        guard status == .notDetermined else {
            openSettings()
            return
        }
        requesting = true
        defer { requesting = false }
        _ = await request()
        refresh()
    }
}

/// The microphone stream `AppState` drives. `MicStreamer` is the real one;
/// tests substitute a fake that records calls and feeds synthetic PCM.
/// Callbacks may run on a worker. Never synchronously wait for the main
/// thread or call stop() from inside one.
public protocol MicrophoneStreaming: AnyObject {
    var onChunk: ((Data) -> Void)? { get set }
    var onLevel: ((Double) -> Void)? { get set }
    var deviceID: UInt32? { get set }
    var hasInputDevice: Bool { get }
    func start() throws
    func stop()
    /// Discard any buffered samples before routing this open mic to another session.
    func discardPendingAudio()
}

public extension MicrophoneStreaming {
    var hasInputDevice: Bool { true }
    func discardPendingAudio() {}
}

/// The audio input calls `MicStreamer` makes, so tests can drive the
/// lifecycle offline without opening a microphone.
protocol AudioInputBackend: AnyObject {
    var permission: AVAuthorizationStatus { get }
    var onConfigurationChange: (() -> Void)? { get set }
    func requestAccess()
    func hasInputDevice(_ deviceID: UInt32?) -> Bool
    func selectDevice(_ deviceID: UInt32?)
    func tapFormat() -> AVAudioFormat
    func installTap(format: AVAudioFormat, handler: @escaping (AVAudioPCMBuffer) -> Void) throws
    func start() throws
    func stop()
    func removeTap()
}

extension AudioInputBackend {
    var onConfigurationChange: (() -> Void)? {
        get { nil }
        set {}
    }
}

/// The real microphone input backed by `AVAudioEngine`.
final class AVAudioEngineInputBackend: AudioInputBackend {
    private let engine: AVAudioEngine
    private var lastDeviceID: UInt32?
    private var appliedDeviceID: UInt32?
    private let inputChannels: (UInt32) -> Int
    private let defaultDeviceID: () -> UInt32?
    private let applyDevice: (UInt32) -> Void
    private let stopEngine: () -> Void
    private let resetEngine: () -> Void
    private let configQueue: OperationQueue = {
        let q = OperationQueue()
        q.name = "com.starixs.StarDive.audio-input-config"
        q.maxConcurrentOperationCount = 1
        q.qualityOfService = .userInitiated
        return q
    }()
    private let callbackLock = NSLock()
    private var _onConfigurationChange: (() -> Void)?
    private var configObserver: NSObjectProtocol?
    var onConfigurationChange: (() -> Void)? {
        get { callbackLock.withLock { _onConfigurationChange } }
        set { callbackLock.withLock { _onConfigurationChange = newValue } }
    }
    var permission: AVAuthorizationStatus { MicStreamer.permission }
    func requestAccess() { AVCaptureDevice.requestAccess(for: .audio) { _ in } }

    init(
        inputChannels: @escaping (UInt32) -> Int = CoreAudioInputs.inputChannels,
        defaultDeviceID: @escaping () -> UInt32? = CoreAudioInputs.defaultInputDeviceID,
        applyDevice: ((UInt32) -> Void)? = nil,
        stopEngine: (() -> Void)? = nil,
        resetEngine: (() -> Void)? = nil
    ) {
        let engine = AVAudioEngine()
        self.engine = engine
        self.inputChannels = inputChannels
        self.defaultDeviceID = defaultDeviceID
        self.applyDevice = applyDevice ?? { deviceID in
            var id = deviceID
            _ = try? tryObjC {
                guard let unit = engine.inputNode.audioUnit else { return }
                _ = AudioUnitSetProperty(unit, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, 0,
                                         &id, UInt32(MemoryLayout<UInt32>.size))
            }
        }
        self.stopEngine = stopEngine ?? {
            _ = try? tryObjC { engine.stop() }
        }
        self.resetEngine = resetEngine ?? {
            _ = try? tryObjC { engine.reset() }
        }
        // Always deliver configuration changes on a dedicated serial OperationQueue
        // (never `queue: nil`) so CoreAudio never synchronously re-enters
        // `MicStreamer.lifecycle` on the same thread and deadlocks.
        self.configObserver = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange, object: engine, queue: configQueue
        ) { [weak self] _ in
            self?.onConfigurationChange?()
        }
    }

    deinit {
        if let configObserver {
            NotificationCenter.default.removeObserver(configObserver)
        }
        configQueue.cancelAllOperations()
    }

    func hasInputDevice(_ deviceID: UInt32?) -> Bool {
        if let id = deviceID, id != kAudioObjectUnknown, inputChannels(id) > 0 { return true }
        return defaultDeviceID() != nil
    }

    func selectDevice(_ deviceID: UInt32?) {
        lastDeviceID = deviceID
        let target: UInt32?
        if let id = deviceID, id != kAudioObjectUnknown, inputChannels(id) > 0 {
            target = id
        } else {
            // System default requested (nil) or the previously chosen device
            // vanished since Settings listed it: explicitly restore the default.
            target = defaultDeviceID()
        }
        guard appliedDeviceID != target else { return }
        resetEngine()
        if let target {
            applyDevice(target)
        }
        appliedDeviceID = target
    }

    func tapFormat() -> AVAudioFormat {
        var resolved: AVAudioFormat?
        _ = try? tryObjC {
            let input = self.engine.inputNode
            resolved = MicStreamer.tapFormat(hardware: input.inputFormat(forBus: 0), node: input.outputFormat(forBus: 0))
        }
        return resolved ?? AVAudioFormat()
    }

    func installTap(format: AVAudioFormat, handler: @escaping (AVAudioPCMBuffer) -> Void) throws {
        guard format.sampleRate > 0, format.channelCount > 0 else {
            throw MicStreamer.StartError.noInputDevice
        }
        do {
            try tryObjC {
                self.engine.inputNode.installTap(onBus: 0, bufferSize: 1024, format: format) { buf, _ in handler(buf) }
            }
        } catch {
            if !hasInputDevice(lastDeviceID) {
                throw MicStreamer.StartError.noInputDevice
            }
            throw MicStreamer.StartError.unavailable
        }
    }

    func start() throws {
        var startError: Error?
        do {
            try tryObjC {
                do { try self.engine.start() } catch { startError = error }
            }
        } catch {
            if !hasInputDevice(lastDeviceID) {
                throw MicStreamer.StartError.noInputDevice
            }
            throw MicStreamer.StartError.unavailable
        }
        if let startError {
            if !hasInputDevice(lastDeviceID) {
                throw MicStreamer.StartError.noInputDevice
            }
            throw startError
        }
    }

    func stop() {
        stopEngine()
        resetEngine()
        appliedDeviceID = nil
    }

    func removeTap() {
        _ = try? tryObjC { self.engine.inputNode.removeTap(onBus: 0) }
    }
}

/// One recording owns one converter and one ordered stream of callbacks.
/// Never retain a tap buffer after its handler returns. A slow UI or client
/// callback must not hold up the audio engine's next tap.
private final class MicRecording {
    private let lock = NSLock()
    private let output: DispatchQueue
    private let onLevel: ((Double) -> Void)?
    private let onChunk: ((Data) -> Void)?
    private var converter: PCMConverter?
    private var chunker = PCMChunker()
    private var cancelled = false

    // An engine may deliver a buffer before start() returns. Hold its value
    // until success, so a failed attempt never publishes audio on a retry.
    private typealias Batch = (level: Double, packets: [Data])
    private var starting: [Batch]? = []

    init(format: AVAudioFormat, output: DispatchQueue, onLevel: ((Double) -> Void)?, onChunk: ((Data) -> Void)?) {
        converter = PCMConverter(from: format)
        self.output = output
        self.onLevel = onLevel
        self.onChunk = onChunk
    }

    func receive(_ buffer: AVAudioPCMBuffer) {
        lock.withLock {
            guard !cancelled, let converter else { return }
            let samples = converter.convert(buffer)
            guard !samples.isEmpty else { return }
            let batch = (AudioLevel.level(samples), chunker.push(samples))
            if starting != nil {
                starting?.append(batch)
            } else {
                enqueue(batch)
            }
        }
    }

    func started() {
        lock.withLock {
            guard !cancelled else {
                starting = nil
                return
            }
            starting?.forEach(enqueue)
            starting = nil
        }
    }

    private func enqueue(_ batch: Batch) {
        output.async { [weak self, onLevel, onChunk] in
            guard let self, !self.lock.withLock({ self.cancelled }) else { return }
            onLevel?(batch.level)
            for packet in batch.packets {
                if self.lock.withLock({ self.cancelled }) { return }
                onChunk?(packet)
            }
        }
    }

    func discardPendingAudio() {
        lock.withLock {
            chunker = PCMChunker()
            converter?.reset()
        }
        // The previous destination has been detached. Drain its already queued
        // packets before the owner attaches another one, without holding lock.
        output.sync {}
    }

    func cancel() {
        lock.withLock {
            cancelled = true
            converter = nil
            chunker = PCMChunker()
            starting = nil
        }
    }

    func finish() {
        let tail = lock.withLock { () -> Data? in
            starting = nil
            converter = nil
            return cancelled ? nil : chunker.flush()
        }
        // Never wait for the consumer with the capture lock held. AppState
        // sends endAudio immediately after stop() returns.
        output.sync {}
        if let tail, !lock.withLock({ cancelled }) { onChunk?(tail) }
        lock.withLock { cancelled = true }
    }
}

/// Microphone -> 24 kHz mono PCM16 chunks. Configure callbacks before start.
/// Start and stop are serialized by the owner of this stream.
public final class MicStreamer: MicrophoneStreaming {
    private let backend: any AudioInputBackend
    private let lifecycle = NSLock()
    private let state = NSLock()
    private let outputQueue = DispatchQueue(label: "com.starixs.StarDive.mic-output")
    private let recoveryQueue = DispatchQueue(label: "com.starixs.StarDive.mic-recovery")
    private var recording: MicRecording?
    private var _wantRunning = false
    private var isRebuilding = false
    private var pendingConfigChange = false
    private var activeRoute: (deviceID: UInt32?, sampleRate: Double, channels: AVAudioChannelCount)?
    private var lastRebuildFinishedAt: TimeInterval = -.infinity
    private var routeChangeGeneration: UInt64 = 0
    private var routeChangeWork: DispatchWorkItem?
    private var _onChunk: ((Data) -> Void)?
    private var _onLevel: ((Double) -> Void)?
    private var _deviceID: UInt32?

    /// Debounce window before rebuilding on `.AVAudioEngineConfigurationChange`
    /// so Bluetooth A2DP<->HFP bursts coalesce into one rebuild. Injectable for tests.
    var routeChangeDebounceDelay: TimeInterval = 0.18
    /// Initial exponential-backoff retry delay when transient hardware/format errors
    /// occur during route switch (e.g. `sampleRate == 0` in Bluetooth HFP handoff).
    var routeChangeRetryBaseDelay: TimeInterval = 0.2
    /// Post-rebuild quiet window to ignore trailing self-triggered CoreAudio
    /// notifications emitted by our own `reset()`/`selectDevice()` when device &
    /// format still match the active stream.
    var selfNotificationQuietWindow: TimeInterval = 0.25
    /// Monotonic clock for `selfNotificationQuietWindow`; injectable for tests.
    var clockNow: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    /// Maximum bounded retries after a failed route-change rebuild.
    var maxRouteChangeRetries: Int = 4
    var logger: ClientLogStore = .shared
    lazy var scheduleRecovery: (TimeInterval, DispatchWorkItem) -> Void = { [recoveryQueue] delay, work in
        recoveryQueue.asyncAfter(deadline: .now() + max(0, delay), execute: work)
    }

    public var running: Bool { state.withLock { recording != nil } }
    var wantRunning: Bool { state.withLock { _wantRunning } }
    public var onChunk: ((Data) -> Void)? {
        get { state.withLock { _onChunk } }
        set { state.withLock { _onChunk = newValue } }
    }
    public var onLevel: ((Double) -> Void)? {
        get { state.withLock { _onLevel } }
        set { state.withLock { _onLevel = newValue } }
    }
    public var deviceID: UInt32? {
        get { state.withLock { _deviceID } }
        set { state.withLock { _deviceID = newValue } }
    }
    public var hasInputDevice: Bool { backend.hasInputDevice(deviceID) }

    public convenience init() { self.init(backend: AVAudioEngineInputBackend()) }
    init(backend: any AudioInputBackend) {
        self.backend = backend
        self.backend.onConfigurationChange = { [weak self] in
            self?.scheduleConfigurationChange()
        }
    }

    deinit {
        backend.onConfigurationChange = nil
        state.withLock {
            _wantRunning = false
            routeChangeGeneration &+= 1
            routeChangeWork?.cancel()
            routeChangeWork = nil
        }
    }

    public static var permission: AVAuthorizationStatus { AVCaptureDevice.authorizationStatus(for: .audio) }

    public enum StartError: Error, Equatable {
        case requested, permission, noInputDevice, unavailable

        public var message: String {
            switch self {
            case .requested: return "Allow microphone access, then try again"
            case .permission: return "Check Microphone in Privacy settings"
            case .noInputDevice: return "No microphone found"
            case .unavailable: return "Microphone unavailable"
            }
        }
    }

    /// An engine can start with silent buffers while access is missing.
    /// A late grant must never open the mic after the user released the key.
    static func requireAccess(_ status: AVAuthorizationStatus, request: () -> Void) throws {
        switch status {
        case .authorized: return
        case .notDetermined:
            request()
            throw StartError.requested
        default: throw StartError.permission
        }
    }

    public func start() throws {
        lifecycle.lock()
        defer { lifecycle.unlock() }
        guard !running else { return }
        try Self.requireAccess(backend.permission, request: backend.requestAccess)
        let devID = deviceID
        guard backend.hasInputDevice(devID) else { throw StartError.noInputDevice }
        backend.selectDevice(devID)
        let format = backend.tapFormat()
        guard format.sampleRate > 0, format.channelCount > 0 else { throw StartError.noInputDevice }
        let (levelCb, chunkCb) = state.withLock { (_onLevel, _onChunk) }
        let current = MicRecording(format: format, output: outputQueue, onLevel: levelCb, onChunk: chunkCb)
        try backend.installTap(format: format) { [weak current] in current?.receive($0) }
        do {
            try backend.start()
        } catch {
            // No started() call, so any early samples are discarded along
            // with this recording. Free bus 0 for a subsequent attempt.
            current.cancel()
            backend.removeTap()
            throw error
        }
        state.withLock {
            routeChangeWork?.cancel()
            routeChangeWork = nil
            routeChangeGeneration &+= 1
            isRebuilding = false
            pendingConfigChange = false
            activeRoute = (devID, format.sampleRate, format.channelCount)
            lastRebuildFinishedAt = -.infinity
            _wantRunning = true
            recording = current
        }
        current.started()
    }

    /// Debounced entry point triggered by CoreAudio's `.AVAudioEngineConfigurationChange`
    /// notification. Coalesces rapid Bluetooth A2DP<->HFP transition bursts and suppresses
    /// self-triggered notifications emitted while rebuilding.
    func scheduleConfigurationChange() {
        enum Decision {
            case ignore
            case checkQuietWindow(active: (deviceID: UInt32?, sampleRate: Double, channels: AVAudioChannelCount), currentDev: UInt32?)
            case schedule(DispatchWorkItem)
        }
        let now = clockNow()
        let first: Decision = state.withLock {
            guard _wantRunning else { return .ignore }
            if isRebuilding {
                // Suppress self-triggered `.AVAudioEngineConfigurationChange` emitted by
                // `backend.stop()` / `engine.reset()` / `selectDevice()` while rebuilding;
                // record a follow-up check in case a real external switch raced us.
                pendingConfigChange = true
                return .ignore
            }
            if recording != nil, let active = activeRoute, now - lastRebuildFinishedAt < selfNotificationQuietWindow {
                return .checkQuietWindow(active: active, currentDev: _deviceID)
            }
            routeChangeWork?.cancel()
            routeChangeGeneration &+= 1
            let gen = routeChangeGeneration
            let work = DispatchWorkItem { [weak self] in
                self?.recoverConfiguration(generation: gen, attempt: 0)
            }
            routeChangeWork = work
            return .schedule(work)
        }
        let work: DispatchWorkItem
        switch first {
        case .ignore:
            return
        case .checkQuietWindow(let active, let currentDev):
            let stillMatches: Bool
            if backend.hasInputDevice(currentDev) {
                let fmt = backend.tapFormat()
                stillMatches = (currentDev == active.deviceID && fmt.sampleRate == active.sampleRate && fmt.channelCount == active.channels)
            } else {
                stillMatches = false
            }
            if stillMatches { return }
            let next: DispatchWorkItem? = state.withLock {
                guard _wantRunning, !isRebuilding else {
                    if isRebuilding { pendingConfigChange = true }
                    return nil
                }
                routeChangeWork?.cancel()
                routeChangeGeneration &+= 1
                let gen = routeChangeGeneration
                let w = DispatchWorkItem { [weak self] in
                    self?.recoverConfiguration(generation: gen, attempt: 0)
                }
                routeChangeWork = w
                return w
            }
            guard let next else { return }
            work = next
        case .schedule(let scheduledWork):
            work = scheduledWork
        }
        logger.log(.audio, "audio input configuration changed; debouncing rebuild (\(Int((routeChangeDebounceDelay * 1000).rounded()))ms)")
        scheduleRecovery(routeChangeDebounceDelay, work)
    }

    /// Rebuilds the input tap and converter seamlessly when CoreAudio changes
    /// hardware route or sample rate (e.g. AirPods HFP switch or USB mic hot-plug).
    /// Performs the initial attempt immediately and schedules bounded exponential
    /// backoff retries if the hardware is still in a transient transition state.
    public func handleConfigurationChange() {
        let gen: UInt64? = state.withLock {
            guard _wantRunning else { return nil }
            routeChangeWork?.cancel()
            routeChangeWork = nil
            pendingConfigChange = false
            routeChangeGeneration &+= 1
            return routeChangeGeneration
        }
        guard let gen else { return }
        logger.log(.audio, "audio input configuration change rebuild requested")
        recoverConfiguration(generation: gen, attempt: 0)
    }

    private func recoverConfiguration(generation: UInt64, attempt: Int) {
        var shouldTriggerFollowUp = false
        lifecycle.withLock {
            let (shouldRun, previous, devID, levelCb, chunkCb): (Bool, MicRecording?, UInt32?, ((Double) -> Void)?, ((Data) -> Void)?) = state.withLock {
                guard _wantRunning, routeChangeGeneration == generation else {
                    return (false, nil, nil, nil, nil)
                }
                isRebuilding = true
                pendingConfigChange = false
                let prev = recording
                recording = nil
                activeRoute = nil
                return (true, prev, _deviceID, _onLevel, _onChunk)
            }
            guard shouldRun else { return }
            defer { state.withLock { isRebuilding = false } }

            if let previous {
                previous.cancel()
                backend.stop()
                backend.removeTap()
            }
            guard backend.permission == .authorized else {
                logger.log(.audio, level: .warning, "audio input rebuild aborted: microphone permission not authorized")
                return
            }
            guard backend.hasInputDevice(devID) else {
                scheduleRetryIfAllowed(generation: generation, attempt: attempt, reason: "no_input_device")
                return
            }
            backend.selectDevice(devID)
            let format = backend.tapFormat()
            guard format.sampleRate > 0, format.channelCount > 0 else {
                scheduleRetryIfAllowed(generation: generation, attempt: attempt,
                                       reason: "invalid_format(rate=\(Int(format.sampleRate)),ch=\(format.channelCount))")
                return
            }
            let fresh = MicRecording(format: format, output: outputQueue, onLevel: levelCb, onChunk: chunkCb)
            do {
                try backend.installTap(format: format) { [weak fresh] in fresh?.receive($0) }
                try backend.start()
            } catch {
                fresh.cancel()
                backend.stop()
                backend.removeTap()
                scheduleRetryIfAllowed(generation: generation, attempt: attempt,
                                       reason: "start_error(\(error.localizedDescription))")
                return
            }
            let (committed, hadPending, currentDev): (Bool, Bool, UInt32?) = state.withLock {
                isRebuilding = false
                guard _wantRunning, routeChangeGeneration == generation else {
                    pendingConfigChange = false
                    return (false, false, _deviceID)
                }
                recording = fresh
                activeRoute = (devID, format.sampleRate, format.channelCount)
                lastRebuildFinishedAt = clockNow()
                routeChangeWork = nil
                let pending = pendingConfigChange
                pendingConfigChange = false
                return (true, pending, _deviceID)
            }
            guard committed else {
                fresh.cancel()
                backend.stop()
                backend.removeTap()
                return
            }
            // Start buffered delivery inside `lifecycle` so a concurrent `stop()`
            // cannot race `fresh.started()` against `MicRecording.finish()`.
            fresh.started()
            logger.log(.audio, "audio input rebuilt after route change attempt=\(attempt) rate=\(Int(format.sampleRate)) ch=\(format.channelCount)")
            if hadPending {
                if !backend.hasInputDevice(currentDev) {
                    shouldTriggerFollowUp = true
                } else {
                    let liveFmt = backend.tapFormat()
                    shouldTriggerFollowUp = (currentDev != devID || liveFmt.sampleRate != format.sampleRate || liveFmt.channelCount != format.channelCount)
                }
            }
        }
        if shouldTriggerFollowUp {
            scheduleConfigurationChange()
        }
    }

    private func scheduleRetryIfAllowed(generation: UInt64, attempt: Int, reason: String) {
        let nextAttempt = attempt + 1
        guard nextAttempt <= maxRouteChangeRetries else {
            logger.log(.audio, level: .error, "audio input route recovery failed after \(attempt) retries reason=\(reason)")
            return
        }
        let delay = routeChangeRetryBaseDelay * pow(2.0, Double(attempt))
        let item: DispatchWorkItem? = state.withLock {
            guard _wantRunning, routeChangeGeneration == generation else { return nil }
            let work = DispatchWorkItem { [weak self] in
                self?.recoverConfiguration(generation: generation, attempt: nextAttempt)
            }
            routeChangeWork = work
            return work
        }
        guard let item else { return }
        logger.log(.audio, level: .warning, "audio input route recovery retry \(nextAttempt)/\(maxRouteChangeRetries) in \(Int((delay * 1000).rounded()))ms reason=\(reason)")
        scheduleRecovery(delay, item)
    }

    /// The format the microphone tap is installed with: the input hardware's
    /// own (public #1207). After a switch to the saved device, the node's
    /// output format can still carry the output device's rate (44.1 kHz with
    /// the input at 48 kHz), and installTap then raises "format mismatch" and
    /// the mic never starts. `PCMConverter` resamples either way. The node's
    /// format stays the fallback when the hardware reports none.
    static func tapFormat(hardware: AVAudioFormat, node: AVAudioFormat) -> AVAudioFormat {
        hardware.sampleRate > 0 && hardware.channelCount > 0 ? hardware : node
    }

    public func discardPendingAudio() {
        state.withLock { recording }?.discardPendingAudio()
    }

    public func stop() {
        let current: MicRecording? = lifecycle.withLock {
            let rec = state.withLock { () -> MicRecording? in
                _wantRunning = false
                isRebuilding = false
                pendingConfigChange = false
                activeRoute = nil
                routeChangeGeneration &+= 1
                routeChangeWork?.cancel()
                routeChangeWork = nil
                defer { recording = nil }
                return recording
            }
            guard let rec else { return nil }
            backend.stop()
            backend.removeTap()
            return rec
        }
        current?.finish()
    }

    // Synthetic buffers are independent of any installed tap.
    private var converter: PCMConverter?
    private var chunker = PCMChunker()
    /// Public so tests can feed generated buffers without a microphone.
    public func handle(_ buf: AVAudioPCMBuffer) {
        if converter == nil { converter = PCMConverter(from: buf.format) }
        guard let samples = converter?.convert(buf), !samples.isEmpty else { return }
        onLevel?(AudioLevel.level(samples))
        for c in chunker.push(samples) { onChunk?(c) }
    }
}

/// Watches whether PCM is still arriving while capture is active. Pure and
/// clock-injected so tests can drive stalls and recoveries without waiting.
/// Any PCM counts, including silence: only missing callbacks are a stall.
public struct MicrophoneAudioWatch: Equatable, Sendable {
    public static let defaultTimeout: TimeInterval = 2.0
    public let timeout: TimeInterval
    private var startedAt: TimeInterval?
    private var lastPCM: TimeInterval?
    private var warned = false

    public init(timeout: TimeInterval = Self.defaultTimeout) { self.timeout = timeout }

    public var isActive: Bool { startedAt != nil }

    public mutating func start(now: TimeInterval) {
        startedAt = now
        lastPCM = nil
        warned = false
    }

    public mutating func stop() {
        startedAt = nil
        lastPCM = nil
        warned = false
    }

    /// A PCM callback arrived. Returns true when this ends a stall that was
    /// already warned about, so the caller can clear the warning once.
    @discardableResult
    public mutating func pcm(now: TimeInterval) -> Bool {
        guard startedAt != nil else { return false }
        lastPCM = now
        let recovered = warned
        warned = false
        return recovered
    }

    /// While a warned stall goes on: seconds since the last PCM (or since
    /// capture started). nil when there is no warned stall.
    public func stalledFor(now: TimeInterval) -> TimeInterval? {
        guard let start = startedAt, warned else { return nil }
        return now - (lastPCM ?? start)
    }

    /// True once per stall, when no PCM arrived for `timeout` seconds since
    /// capture started or the last callback.
    public mutating func check(now: TimeInterval) -> Bool {
        guard let start = startedAt, !warned else { return false }
        guard now - (lastPCM ?? start) >= timeout else { return false }
        warned = true
        return true
    }
}

/// Main-queue playback reference for Seed's 24 kHz mono stream. Match the
/// waveform, never gate the mic on playback time or microphone volume alone.
struct PlaybackEcho {
    private let rate = 24_000.0
    private let history = 12_000 // half a second at 24 kHz
    private var reference: [Double] = []
    private var end = 0.0

    mutating func append(_ pcm: Data, at now: Double) {
        guard pcm.count.isMultiple(of: 2) else { return }
        if now > end {
            // Keep short gaps on the playback timeline for delayed taps.
            let gap = Int((now - end) * rate)
            if gap >= history { reference.removeAll() }
            else { reference.append(contentsOf: repeatElement(0, count: gap)) }
            end = now
        }
        // Retire old playback even if the microphone stops delivering.
        let queued = Int((end - now) * rate)
        reference.removeFirst(max(0, reference.count - queued - history))
        reference += samples(pcm)
        end += Double(pcm.count / 2) / rate
    }

    private func samples(_ pcm: Data) -> [Double] {
        pcm.withUnsafeBytes { bytes in
            stride(from: 0, to: bytes.count, by: 2).map {
                Double(bytes.loadUnaligned(fromByteOffset: $0, as: Int16.self))
            }
        }
    }

    mutating func subtract(from pcm: Data, capturedAt time: Double) -> Data {
        guard !reference.isEmpty else { return pcm }
        // Search only the last half second (output latency, room and tap
        // buffering). Exclude audio queued for playback after capture.
        let played = reference.count - Int((end - time) * rate)
        reference.removeFirst(min(reference.count, max(0, played - history)))
        let available = min(played, history, reference.count)
        let n = pcm.count / 2
        guard pcm.count.isMultiple(of: 2), (480...960).contains(n), available >= n else { return pcm }
        let mic = samples(pcm)
        let energy = vDSP.sumOfSquares(mic)
        guard energy > 0 else { return pcm }

        // Sliding normalized correlation across packet boundaries. Only
        // subtract a fitted copy when it explains most of the mic energy.
        var dots = [Double](repeating: 0, count: available - n + 1)
        vDSP_convD(reference, 1, mic, 1, &dots, 1, vDSP_Length(dots.count), vDSP_Length(n))
        var power = vDSP.sumOfSquares(reference.prefix(n))
        var best = energy * 0.8
        var match: (offset: Int, gain: Double)?
        for i in dots.indices {
            if i > 0 {
                let old = reference[i - 1], new = reference[i + n - 1]
                power += new * new - old * old
            }
            guard power > 0 else { continue }
            let explained = dots[i] * dots[i] / power
            if explained > best {
                best = explained
                match = (i, dots[i] / power)
            }
        }
        guard let match else { return pcm }
        return PCMChunker.littleEndian(mic.indices.map {
            Int16(clamping: Int((mic[$0] - match.gain * reference[match.offset + $0]).rounded()))
        })
    }
}
