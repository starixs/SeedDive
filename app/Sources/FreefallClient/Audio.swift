import Accelerate
import AudioToolbox
import AVFoundation
import Combine
import CoreAudio
import Foundation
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
    var onFailure: ((Error) -> Void)? { get set }
    var deviceID: UInt32? { get set }
    var hasInputDevice: Bool { get }
    func start() throws
    func stop()
    /// Discard any buffered samples before routing this open mic to another session.
    func discardPendingAudio()
}

public extension MicrophoneStreaming {
    var onFailure: ((Error) -> Void)? {
        get { nil }
        set {}
    }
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
    private var configObserver: NSObjectProtocol?
    var onConfigurationChange: (() -> Void)?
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
        self.configObserver = NotificationCenter.default.addObserver(
            forName: .AVAudioEngineConfigurationChange, object: engine, queue: nil
        ) { [weak self] _ in
            self?.onConfigurationChange?()
        }
    }

    deinit {
        if let configObserver {
            NotificationCenter.default.removeObserver(configObserver)
        }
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
        if appliedDeviceID != target {
            resetEngine()
        }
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
    private let output = DispatchQueue(label: "com.starixs.StarDive.mic-output")
    private let onLevel: ((Double) -> Void)?
    private let onChunk: ((Data) -> Void)?
    private var converter: PCMConverter?
    private var chunker = PCMChunker()

    // An engine may deliver a buffer before start() returns. Hold its value
    // until success, so a failed attempt never publishes audio on a retry.
    private typealias Batch = (level: Double, packets: [Data])
    private var starting: [Batch]? = []

    init(format: AVAudioFormat, onLevel: ((Double) -> Void)?, onChunk: ((Data) -> Void)?) {
        converter = PCMConverter(from: format)
        self.onLevel = onLevel
        self.onChunk = onChunk
    }

    func receive(_ buffer: AVAudioPCMBuffer) {
        lock.withLock {
            guard let converter else { return }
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
            starting?.forEach(enqueue)
            starting = nil
        }
    }

    private func enqueue(_ batch: Batch) {
        output.async { [onLevel, onChunk] in
            onLevel?(batch.level)
            for packet in batch.packets { onChunk?(packet) }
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
            converter = nil
            chunker = PCMChunker()
            starting = nil
        }
    }

    func finish() {
        let tail = lock.withLock {
            converter = nil
            return chunker.flush()
        }
        // Never wait for the consumer with the capture lock held. AppState
        // sends endAudio immediately after stop() returns.
        output.sync {}
        if let tail { onChunk?(tail) }
    }
}

/// Microphone -> 24 kHz mono PCM16 chunks. Configure callbacks before start.
/// Start and stop are serialized by the owner of this stream.
public final class MicStreamer: MicrophoneStreaming {
    private let backend: any AudioInputBackend
    private let lifecycle = NSLock()
    private let state = NSLock()
    private var recording: MicRecording?
    public var running: Bool { state.withLock { recording != nil } }
    public var onChunk: ((Data) -> Void)?
    public var onLevel: ((Double) -> Void)?
    public var onFailure: ((Error) -> Void)?
    public var deviceID: UInt32?
    public var hasInputDevice: Bool { backend.hasInputDevice(deviceID) }

    public convenience init() { self.init(backend: AVAudioEngineInputBackend()) }
    init(backend: any AudioInputBackend) {
        self.backend = backend
        self.backend.onConfigurationChange = { [weak self] in
            self?.handleConfigurationChange()
        }
    }

    deinit {
        backend.onConfigurationChange = nil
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
        guard backend.hasInputDevice(deviceID) else { throw StartError.noInputDevice }
        backend.selectDevice(deviceID)
        let format = backend.tapFormat()
        guard format.sampleRate > 0, format.channelCount > 0 else { throw StartError.noInputDevice }
        let current = MicRecording(format: format, onLevel: onLevel, onChunk: onChunk)
        try backend.installTap(format: format) { [weak current] in current?.receive($0) }
        do {
            try backend.start()
        } catch {
            // No started() call, so any early samples are discarded along
            // with this recording. Free bus 0 for a subsequent attempt.
            backend.removeTap()
            throw error
        }
        state.withLock { recording = current }
        current.started()
    }

    /// Rebuilds the input tap and converter seamlessly when CoreAudio changes
    /// hardware route or sample rate (e.g. AirPods HFP switch or USB mic hot-plug).
    public func handleConfigurationChange() {
        lifecycle.lock()
        defer { lifecycle.unlock() }
        let previous = state.withLock { () -> MicRecording? in
            defer { recording = nil }
            return recording
        }
        guard let previous else { return }
        previous.cancel()
        backend.stop()
        backend.removeTap()
        guard backend.permission == .authorized, backend.hasInputDevice(deviceID) else { return }
        backend.selectDevice(deviceID)
        let format = backend.tapFormat()
        guard format.sampleRate > 0, format.channelCount > 0 else { return }
        let fresh = MicRecording(format: format, onLevel: onLevel, onChunk: onChunk)
        do {
            try backend.installTap(format: format) { [weak fresh] in fresh?.receive($0) }
            try backend.start()
        } catch {
            backend.removeTap()
            return
        }
        state.withLock { recording = fresh }
        fresh.started()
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
            let rec = state.withLock {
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
