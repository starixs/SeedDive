import Accelerate
import AudioToolbox
import AVFoundation
import Combine
import CoreAudio
import Foundation
import FreefallCore
import FreefallObjCBridge
import os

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
    var lastFailure: Error? { get }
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
    var lastFailure: Error? { nil }
    var hasInputDevice: Bool { true }
    func discardPendingAudio() {}
}

/// The audio input calls `MicStreamer` makes, so tests can drive the
/// lifecycle offline without opening a microphone.
protocol AudioInputBackend: AnyObject {
    var permission: AVAuthorizationStatus { get }
    var onConfigurationChange: (() -> Void)? { get set }
    var onGuardedConfigurationChange: ((@escaping () -> Bool) -> Void)? { get set }
    var onRuntimeFailure: ((Error, @escaping () -> Bool) -> Void)? { get set }
    var lastSelectionError: Error? { get }
    func requestAccess()
    func hasInputDevice(_ deviceID: UInt32?) -> Bool
    func selectDevice(_ deviceID: UInt32?)
    func tapFormat() -> AVAudioFormat
    func liveRouteMatches(preferredDeviceID: UInt32?, sampleRate: Double, channels: AVAudioChannelCount) -> Bool
    func installTap(format: AVAudioFormat, handler: @escaping (AVAudioPCMBuffer) -> Void) throws
    func start() throws
    func stop()
    func removeTap()
    func discardPendingCapture()
}

extension AudioInputBackend {
    var onConfigurationChange: (() -> Void)? {
        get { nil }
        set {}
    }
    var onGuardedConfigurationChange: ((@escaping () -> Bool) -> Void)? {
        get { nil }
        set {}
    }
    var onRuntimeFailure: ((Error, @escaping () -> Bool) -> Void)? {
        get { nil }
        set {}
    }
    var lastSelectionError: Error? { nil }
    func liveRouteMatches(preferredDeviceID: UInt32?, sampleRate: Double, channels: AVAudioChannelCount) -> Bool {
        guard hasInputDevice(preferredDeviceID) else { return false }
        let fmt = tapFormat()
        return abs(fmt.sampleRate - sampleRate) <= 1.0 && fmt.channelCount == channels
    }
    func discardPendingCapture() {}
}

enum InputDeviceResolution: Equatable {
    case resolved(deviceID: UInt32, followingDefault: Bool)
    case none
}

enum InputRouteChange: Equatable {
    case defaultInputChanged
    case deviceAliveChanged
    case sampleRateChanged
    case streamConfigurationChanged
}

private func coreAudioInputRenderCallback(
    inRefCon: UnsafeMutableRawPointer,
    ioActionFlags: UnsafeMutablePointer<AudioUnitRenderActionFlags>,
    inTimeStamp: UnsafePointer<AudioTimeStamp>,
    inBusNumber: UInt32,
    inNumberFrames: UInt32,
    ioData: UnsafeMutablePointer<AudioBufferList>?
) -> OSStatus {
    let context = Unmanaged<CoreAudioRenderContext>.fromOpaque(inRefCon).takeUnretainedValue()
    return context.render(
        ioActionFlags: ioActionFlags,
        inTimeStamp: inTimeStamp,
        inBusNumber: inBusNumber,
        inNumberFrames: inNumberFrames
    )
}

/// Bounded preallocated ring bridge from CoreAudio's RT IO thread to a serial
/// capture queue. RT callbacks never allocate or block: frames copy into fixed
/// slots and wake the consumer via a preallocated DispatchSourceUserDataAdd.
final class CoreAudioRenderContext {
    static let defaultSlotCount = 32
    static let renderErrorThreshold = 10

    private struct RingState: Sendable {
        var readIndex = 0
        var writeIndex = 0
        var queuedCount = 0
        var discardEpoch: UInt64 = 0
        var consecutiveRenderErrors = 0
        var reportedRenderFailure = false
        var pendingRenderFailureStatus: OSStatus?
        var sourceCancelled = false
    }

    let unit: AudioComponentInstance?
    let format: AVAudioFormat
    let channelCount: Int
    let maxFrames: UInt32
    let slotCount: Int
    let captureQueue: DispatchQueue
    let handler: (AVAudioPCMBuffer) -> Void
    private let onRenderFailure: ((OSStatus) -> Void)?
    private let captureQueueKey = DispatchSpecificKey<UInt8>()

    private let scratchChannels: UnsafeMutableBufferPointer<UnsafeMutablePointer<Float>>
    private let renderedChannelPtrs: UnsafeMutableBufferPointer<UnsafeMutablePointer<Float>>
    private let bufferListStorage: UnsafeMutableAudioBufferListPointer
    private let slotChannels: UnsafeMutableBufferPointer<UnsafeMutablePointer<Float>>
    private let slotFrames: UnsafeMutablePointer<Int>
    private let slotEpochs: UnsafeMutablePointer<UInt64>
    private let wakeSource: DispatchSourceUserDataAdd
    private let ringState = OSAllocatedUnfairLock(initialState: RingState())

    init(unit: AudioComponentInstance?, format: AVAudioFormat, maxFrames: UInt32,
         slotCount: Int = CoreAudioRenderContext.defaultSlotCount,
         captureQueue: DispatchQueue,
         handler: @escaping (AVAudioPCMBuffer) -> Void,
         onRenderFailure: ((OSStatus) -> Void)? = nil) {
        let channels = Int(format.channelCount)
        let capacity = max(4096, maxFrames)
        let ringSlots = max(2, slotCount)
        self.unit = unit
        self.format = format
        self.channelCount = channels
        self.maxFrames = capacity
        self.slotCount = ringSlots
        self.captureQueue = captureQueue
        self.handler = handler
        self.onRenderFailure = onRenderFailure

        let scratch = UnsafeMutableBufferPointer<UnsafeMutablePointer<Float>>.allocate(capacity: channels)
        let renderedPtrs = UnsafeMutableBufferPointer<UnsafeMutablePointer<Float>>.allocate(capacity: channels)
        for ch in 0..<channels {
            let ptr = UnsafeMutablePointer<Float>.allocate(capacity: Int(capacity))
            scratch[ch] = ptr
            renderedPtrs[ch] = ptr
        }
        self.scratchChannels = scratch
        self.renderedChannelPtrs = renderedPtrs

        let storage = AudioBufferList.allocate(maximumBuffers: channels)
        for ch in 0..<channels {
            storage[ch] = AudioBuffer(
                mNumberChannels: 1,
                mDataByteSize: capacity * UInt32(MemoryLayout<Float>.size),
                mData: UnsafeMutableRawPointer(scratch[ch])
            )
        }
        self.bufferListStorage = storage

        let totalSlotBuffers = ringSlots * channels
        let ringBuffers = UnsafeMutableBufferPointer<UnsafeMutablePointer<Float>>.allocate(capacity: totalSlotBuffers)
        for i in 0..<totalSlotBuffers {
            ringBuffers[i] = UnsafeMutablePointer<Float>.allocate(capacity: Int(capacity))
        }
        self.slotChannels = ringBuffers
        let framesPtr = UnsafeMutablePointer<Int>.allocate(capacity: ringSlots)
        framesPtr.initialize(repeating: 0, count: ringSlots)
        self.slotFrames = framesPtr
        let epochsPtr = UnsafeMutablePointer<UInt64>.allocate(capacity: ringSlots)
        epochsPtr.initialize(repeating: 0, count: ringSlots)
        self.slotEpochs = epochsPtr

        captureQueue.setSpecific(key: captureQueueKey, value: 1)
        let source = DispatchSource.makeUserDataAddSource(queue: captureQueue)
        self.wakeSource = source
        source.setEventHandler { [weak self] in
            self?.drainAvailable()
        }
        source.resume()
    }

    deinit {
        let shouldCancel = ringState.withLock { state -> Bool in
            defer { state.sourceCancelled = true }
            return !state.sourceCancelled
        }
        if shouldCancel {
            wakeSource.cancel()
        }
        captureQueue.setSpecific(key: captureQueueKey, value: nil)
        for ch in 0..<channelCount { scratchChannels[ch].deallocate() }
        scratchChannels.deallocate()
        renderedChannelPtrs.deallocate()
        for i in 0..<(slotCount * channelCount) { slotChannels[i].deallocate() }
        slotChannels.deallocate()
        slotFrames.deallocate()
        slotEpochs.deallocate()
        free(bufferListStorage.unsafeMutablePointer)
    }

    func currentDiscardEpochNonBlocking() -> UInt64? {
        ringState.withLockIfAvailable { $0.discardEpoch }
    }

    func render(
        ioActionFlags: UnsafeMutablePointer<AudioUnitRenderActionFlags>,
        inTimeStamp: UnsafePointer<AudioTimeStamp>,
        inBusNumber: UInt32,
        inNumberFrames: UInt32
    ) -> OSStatus {
        guard let unit else { return noErr }
        return renderWith(
            ioActionFlags: ioActionFlags,
            inTimeStamp: inTimeStamp,
            inBusNumber: inBusNumber,
            inNumberFrames: inNumberFrames
        ) { flags, ts, bus, count, abl in
            AudioUnitRender(unit, flags, ts, bus, count, abl)
        }
    }

    /// Runs the RT render sequence with an injectable render call so tests can
    /// verify `mNumberBuffers` resets and `mData` pointer redirects offline.
    func renderWith(
        ioActionFlags: UnsafeMutablePointer<AudioUnitRenderActionFlags>,
        inTimeStamp: UnsafePointer<AudioTimeStamp>,
        inBusNumber: UInt32,
        inNumberFrames: UInt32,
        invoke: (
            UnsafeMutablePointer<AudioUnitRenderActionFlags>,
            UnsafePointer<AudioTimeStamp>,
            UInt32,
            UInt32,
            UnsafeMutablePointer<AudioBufferList>
        ) -> OSStatus
    ) -> OSStatus {
        guard inNumberFrames > 0, channelCount > 0 else { return noErr }
        guard inNumberFrames <= maxFrames else {
            recordRenderError(kAudioUnitErr_TooManyFramesToProcess)
            return kAudioUnitErr_TooManyFramesToProcess
        }
        guard let renderEpoch = currentDiscardEpochNonBlocking() else { return noErr }
        let frames = Int(inNumberFrames)
        let bytesPerChannel = frames * MemoryLayout<Float>.size
        bufferListStorage.unsafeMutablePointer.pointee.mNumberBuffers = UInt32(channelCount)
        for ch in 0..<channelCount {
            bufferListStorage[ch].mNumberChannels = 1
            bufferListStorage[ch].mDataByteSize = UInt32(bytesPerChannel)
            bufferListStorage[ch].mData = UnsafeMutableRawPointer(scratchChannels[ch])
        }
        let status = invoke(ioActionFlags, inTimeStamp, inBusNumber,
                            inNumberFrames, bufferListStorage.unsafeMutablePointer)
        guard status == noErr else {
            recordRenderError(status)
            return status
        }
        let returnedBuffers = Int(bufferListStorage.unsafeMutablePointer.pointee.mNumberBuffers)
        guard returnedBuffers >= channelCount else { return noErr }
        var renderedBytes = bytesPerChannel
        for ch in 0..<channelCount {
            guard let data = bufferListStorage[ch].mData else { return noErr }
            renderedBytes = min(renderedBytes, Int(bufferListStorage[ch].mDataByteSize))
            renderedChannelPtrs[ch] = data.assumingMemoryBound(to: Float.self)
        }
        let renderedFrames = renderedBytes / MemoryLayout<Float>.size
        guard renderedFrames > 0 else { return noErr }
        _ = enqueuePointers(UnsafeBufferPointer(renderedChannelPtrs), frames: renderedFrames,
                            expectedEpoch: renderEpoch, resetRenderErrors: true)
        return noErr
    }

    /// Testable entry point for pushing already-rendered non-interleaved Float32 frames.
    /// When `expectedEpoch` is supplied, frames captured before a discard boundary are dropped.
    @discardableResult
    func enqueue(channels: [UnsafeMutablePointer<Float>], frames: Int, expectedEpoch: UInt64? = nil) -> Bool {
        channels.withUnsafeBufferPointer { ptrs in
            enqueuePointers(ptrs, frames: frames, expectedEpoch: expectedEpoch, resetRenderErrors: false)
        }
    }

    @discardableResult
    private func enqueuePointers(
        _ channels: UnsafeBufferPointer<UnsafeMutablePointer<Float>>,
        frames: Int,
        expectedEpoch: UInt64?,
        resetRenderErrors: Bool
    ) -> Bool {
        guard frames > 0, frames <= Int(maxFrames), channels.count == channelCount else { return false }
        let bytesPerChannel = frames * MemoryLayout<Float>.size
        let enqueued = ringState.withLockIfAvailableUnchecked { state -> Bool in
            if resetRenderErrors {
                state.consecutiveRenderErrors = 0
            }
            if let expectedEpoch, expectedEpoch != state.discardEpoch {
                return false
            }
            guard state.queuedCount < slotCount else {
                return false
            }
            let writeIdx = state.writeIndex
            let baseSlot = writeIdx * channelCount
            for ch in 0..<channelCount {
                memcpy(slotChannels[baseSlot + ch], channels[ch], bytesPerChannel)
            }
            slotFrames[writeIdx] = frames
            slotEpochs[writeIdx] = state.discardEpoch
            state.writeIndex = (writeIdx + 1) % slotCount
            state.queuedCount += 1
            return true
        } ?? false

        if enqueued {
            wakeSource.add(data: 1)
        }
        return enqueued
    }

    func recordRenderError(_ status: OSStatus) {
        let shouldWake = ringState.withLockIfAvailable { state -> Bool in
            state.consecutiveRenderErrors += 1
            guard !state.reportedRenderFailure, state.consecutiveRenderErrors >= Self.renderErrorThreshold else {
                return false
            }
            state.reportedRenderFailure = true
            state.pendingRenderFailureStatus = status
            return true
        } ?? false
        if shouldWake {
            wakeSource.add(data: 1)
        }
    }

    private func runOnCaptureQueue(_ body: () -> Void) {
        if DispatchQueue.getSpecific(key: captureQueueKey) == 1 {
            body()
        } else {
            captureQueue.sync(execute: body)
        }
    }

    func discardPending() {
        ringState.withLock { state in
            state.discardEpoch &+= 1
        }
        runOnCaptureQueue {
            self.drainAvailable()
        }
    }

    func stopAndDrain() {
        let shouldCancel = ringState.withLock { state -> Bool in
            defer { state.sourceCancelled = true }
            return !state.sourceCancelled
        }
        if shouldCancel {
            wakeSource.cancel()
        }
        runOnCaptureQueue {
            self.drainAvailable()
        }
    }

    private func drainAvailable() {
        while drainOne() {}
        let failureStatus = ringState.withLock { state -> OSStatus? in
            defer { state.pendingRenderFailureStatus = nil }
            return state.pendingRenderFailureStatus
        }
        if let failureStatus {
            onRenderFailure?(failureStatus)
        }
    }

    private func drainOne() -> Bool {
        enum PopResult: Sendable {
            case empty
            case skippedStale
            case ready(slotIndex: Int, frames: Int, epoch: UInt64)
        }
        let popped = ringState.withLockUnchecked { state -> PopResult in
            guard state.queuedCount > 0 else { return .empty }
            let idx = state.readIndex
            let frames = slotFrames[idx]
            let slotEpoch = slotEpochs[idx]
            if slotEpoch != state.discardEpoch {
                state.readIndex = (idx + 1) % slotCount
                state.queuedCount -= 1
                return .skippedStale
            }
            return .ready(slotIndex: idx, frames: frames, epoch: slotEpoch)
        }
        switch popped {
        case .empty:
            return false
        case .skippedStale:
            return true
        case .ready(let idx, let frames, let slotEpoch):
            let bytesPerChannel = frames * MemoryLayout<Float>.size
            let pcm = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(frames))
            if let pcm, let dst = pcm.floatChannelData {
                pcm.frameLength = AVAudioFrameCount(frames)
                let baseSlot = idx * channelCount
                for ch in 0..<channelCount {
                    memcpy(dst[ch], slotChannels[baseSlot + ch], bytesPerChannel)
                }
            }

            let stillValid = ringState.withLock { state -> Bool in
                state.readIndex = (state.readIndex + 1) % slotCount
                state.queuedCount -= 1
                return slotEpoch == state.discardEpoch
            }

            if stillValid, let pcm {
                handler(pcm)
            }
            return true
        }
    }
}

/// Pure input-only CoreAudio AUHAL microphone backend.
/// Disabling the output bus (EnableIO=0 on bus 0) prevents macOS from creating
/// a CADefaultDeviceAggregate across output and input devices, avoiding Bluetooth
/// HFP downgrades and AUHAL device-override loops.
final class CoreAudioInputBackend: AudioInputBackend {
    private static let log = Logger(subsystem: "com.starixs.StarDive", category: "Audio")
    private static let routeCoalesceDelay: TimeInterval = 0.08

    private struct StagedUnit {
        let unit: AudioComponentInstance
        let deviceID: UInt32
        let followingDefault: Bool
        let format: AVAudioFormat
        let inputChannels: Int
        let maxFrames: UInt32
    }

    private struct RouteSnapshot {
        let deviceID: UInt32
        let followingDefault: Bool
        let sampleRate: Double
        let inputChannels: Int
        var renderFailed = false
    }

    private struct InstalledListener {
        let objectID: AudioObjectID
        var address: AudioObjectPropertyAddress
        let blockToken: AnyObject
    }

    typealias HALListenerAdd = (
        AudioObjectID,
        UnsafePointer<AudioObjectPropertyAddress>,
        DispatchQueue?,
        @escaping AudioObjectPropertyListenerBlock
    ) -> (OSStatus, AnyObject?)

    typealias HALListenerRemove = (
        AudioObjectID,
        UnsafePointer<AudioObjectPropertyAddress>,
        DispatchQueue?,
        AnyObject
    ) -> OSStatus

    private static func defaultAddHALListener(
        objectID: AudioObjectID,
        address: UnsafePointer<AudioObjectPropertyAddress>,
        queue: DispatchQueue?,
        block: @escaping AudioObjectPropertyListenerBlock
    ) -> (OSStatus, AnyObject?) {
        var status: OSStatus = noErr
        let token = FreefallHALAddPropertyListenerBlock(objectID, address, queue, block, &status)
        return (status, token)
    }

    private static func defaultRemoveHALListener(
        objectID: AudioObjectID,
        address: UnsafePointer<AudioObjectPropertyAddress>,
        queue: DispatchQueue?,
        token: AnyObject
    ) -> OSStatus {
        guard let halToken = token as? FreefallHALListenerToken else {
            return kAudioHardwareBadObjectError
        }
        return FreefallHALRemovePropertyListenerBlock(objectID, address, queue, halToken)
    }

    private let inputChannels: (UInt32) -> Int
    private let defaultDeviceID: () -> UInt32?
    private let isDeviceAlive: (UInt32) -> Bool
    private let nominalSampleRate: (UInt32) -> Double?
    private let addPropertyListener: HALListenerAdd
    private let removePropertyListener: HALListenerRemove
    let listenerQueue: DispatchQueue
    private let listenerLock = NSLock()
    private var listenerGeneration: UInt64 = 0
    private var routeSnapshot: RouteSnapshot?
    private var installedListeners: [InstalledListener] = []
    private var pendingRebuildWork: DispatchWorkItem?
    private var lastRenderRecoveryAt: TimeInterval = -.infinity

    /// Cooldown governing render-failure self-healing so transient route-switch
    /// render errors trigger at most one rebuild per window without looping forever.
    var renderFailureRecoveryCooldown: TimeInterval = 10.0
    var clockNow: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }

    private var _lastDeviceID: UInt32?
    private var lastDeviceID: UInt32? {
        get { listenerLock.withLock { _lastDeviceID } }
        set { listenerLock.withLock { _lastDeviceID = newValue } }
    }
    private(set) var lastSelectionError: Error?
    private var staged: StagedUnit?
    private var renderContext: CoreAudioRenderContext?
    private var activeCaptureQueue: DispatchQueue?
    private var initialized = false
    private var unitRunning = false

    private var _onConfigurationChange: (() -> Void)?
    private var _onGuardedConfigurationChange: ((@escaping () -> Bool) -> Void)?
    private var _onRuntimeFailure: ((Error, @escaping () -> Bool) -> Void)?

    var onConfigurationChange: (() -> Void)? {
        get { listenerLock.withLock { _onConfigurationChange } }
        set { listenerLock.withLock { _onConfigurationChange = newValue } }
    }
    var onGuardedConfigurationChange: ((@escaping () -> Bool) -> Void)? {
        get { listenerLock.withLock { _onGuardedConfigurationChange } }
        set { listenerLock.withLock { _onGuardedConfigurationChange = newValue } }
    }
    var onRuntimeFailure: ((Error, @escaping () -> Bool) -> Void)? {
        get { listenerLock.withLock { _onRuntimeFailure } }
        set { listenerLock.withLock { _onRuntimeFailure = newValue } }
    }
    var permission: AVAuthorizationStatus { MicStreamer.permission }
    func requestAccess() { AVCaptureDevice.requestAccess(for: .audio) { _ in } }

    init(
        inputChannels: @escaping (UInt32) -> Int = CoreAudioInputs.inputChannels,
        defaultDeviceID: @escaping () -> UInt32? = CoreAudioInputs.defaultInputDeviceID,
        isDeviceAlive: @escaping (UInt32) -> Bool = CoreAudioInputs.isDeviceAlive,
        nominalSampleRate: @escaping (UInt32) -> Double? = CoreAudioInputs.nominalSampleRate,
        addPropertyListener: @escaping HALListenerAdd = CoreAudioInputBackend.defaultAddHALListener,
        removePropertyListener: @escaping HALListenerRemove = CoreAudioInputBackend.defaultRemoveHALListener,
        listenerQueue: DispatchQueue = DispatchQueue(label: "com.starixs.StarDive.mic-route", qos: .userInitiated)
    ) {
        self.inputChannels = inputChannels
        self.defaultDeviceID = defaultDeviceID
        self.isDeviceAlive = isDeviceAlive
        self.nominalSampleRate = nominalSampleRate
        self.addPropertyListener = addPropertyListener
        self.removePropertyListener = removePropertyListener
        self.listenerQueue = listenerQueue
    }

    deinit {
        teardownUnit()
    }

    static func resolveDevice(
        preferred deviceID: UInt32?,
        inputChannels: (UInt32) -> Int,
        defaultDeviceID: () -> UInt32?
    ) -> InputDeviceResolution {
        if let id = deviceID, id != kAudioObjectUnknown, inputChannels(id) > 0 {
            return .resolved(deviceID: id, followingDefault: false)
        }
        if let def = defaultDeviceID(), def != kAudioObjectUnknown, inputChannels(def) > 0 {
            return .resolved(deviceID: def, followingDefault: true)
        }
        return .none
    }

    static func makeClientFormat(
        sampleRate: Double,
        channels: UInt32,
        preferredLayout: AVAudioChannelLayout?
    ) -> AVAudioFormat? {
        guard sampleRate > 0, channels > 0 else { return nil }
        if channels == 1 {
            return AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: 1)
        }
        if channels == 2 {
            if let layout = preferredLayout, layout.channelCount == 2 {
                return AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: sampleRate,
                                     interleaved: false, channelLayout: layout)
            }
            return AVAudioFormat(standardFormatWithSampleRate: sampleRate, channels: 2)
        }
        let layout: AVAudioChannelLayout?
        if let preferredLayout, preferredLayout.channelCount == channels {
            layout = preferredLayout
        } else {
            layout = AVAudioChannelLayout(layoutTag: kAudioChannelLayoutTag_DiscreteInOrder | channels)
        }
        guard let layout else { return nil }
        return AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: sampleRate,
                             interleaved: false, channelLayout: layout)
    }

    static func shouldRebuild(
        change: InputRouteChange,
        boundDeviceID: UInt32,
        followingDefault: Bool,
        boundSampleRate: Double,
        boundChannels: Int,
        isAlive: (UInt32) -> Bool,
        inputChannels: (UInt32) -> Int,
        nominalSampleRate: (UInt32) -> Double?,
        defaultDeviceID: () -> UInt32?
    ) -> Bool {
        switch change {
        case .defaultInputChanged:
            return followingDefault && defaultDeviceID() != boundDeviceID
        case .deviceAliveChanged:
            return !isAlive(boundDeviceID) || inputChannels(boundDeviceID) == 0
        case .sampleRateChanged:
            guard isAlive(boundDeviceID), let rate = nominalSampleRate(boundDeviceID) else { return true }
            return abs(rate - boundSampleRate) > 1.0
        case .streamConfigurationChanged:
            return inputChannels(boundDeviceID) != boundChannels
        }
    }

    static func detectRouteDrift(
        boundDeviceID: UInt32,
        followingDefault: Bool,
        boundSampleRate: Double,
        boundChannels: Int,
        isAlive: (UInt32) -> Bool,
        inputChannels: (UInt32) -> Int,
        nominalSampleRate: (UInt32) -> Double?,
        defaultDeviceID: () -> UInt32?
    ) -> InputRouteChange? {
        let checks: [InputRouteChange] = followingDefault
            ? [.deviceAliveChanged, .defaultInputChanged, .sampleRateChanged, .streamConfigurationChanged]
            : [.deviceAliveChanged, .sampleRateChanged, .streamConfigurationChanged]
        for change in checks {
            if shouldRebuild(
                change: change,
                boundDeviceID: boundDeviceID,
                followingDefault: followingDefault,
                boundSampleRate: boundSampleRate,
                boundChannels: boundChannels,
                isAlive: isAlive,
                inputChannels: inputChannels,
                nominalSampleRate: nominalSampleRate,
                defaultDeviceID: defaultDeviceID
            ) {
                return change
            }
        }
        return nil
    }

    private static func preferredInputChannelLayout(_ id: AudioDeviceID) -> AVAudioChannelLayout? {
        guard id != kAudioObjectUnknown else { return nil }
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyPreferredChannelLayout,
            mScope: kAudioDevicePropertyScopeInput,
            mElement: kAudioObjectPropertyElementMain
        )
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(id, &addr, 0, nil, &size) == noErr,
              size >= UInt32(MemoryLayout<AudioChannelLayout>.size) else { return nil }
        let raw = UnsafeMutableRawPointer.allocate(byteCount: Int(size), alignment: MemoryLayout<AudioChannelLayout>.alignment)
        defer { raw.deallocate() }
        guard AudioObjectGetPropertyData(id, &addr, 0, nil, &size, raw) == noErr else { return nil }
        let ptr = raw.assumingMemoryBound(to: AudioChannelLayout.self)
        let layout = AVAudioChannelLayout(layout: ptr)
        return layout.channelCount > 0 ? layout : nil
    }

    func hasInputDevice(_ deviceID: UInt32?) -> Bool {
        Self.resolveDevice(preferred: deviceID, inputChannels: inputChannels, defaultDeviceID: defaultDeviceID) != .none
    }

    func selectDevice(_ deviceID: UInt32?) {
        teardownUnit()
        lastDeviceID = deviceID
        lastSelectionError = nil
        guard case .resolved(let targetID, let followingDefault) = Self.resolveDevice(
            preferred: deviceID,
            inputChannels: inputChannels,
            defaultDeviceID: defaultDeviceID
        ) else {
            Self.log.error("selectDevice failed: no available input device")
            return
        }

        func recordFailure(_ step: String, _ status: OSStatus, dispose unit: AudioComponentInstance? = nil) {
            Self.log.error("AUHAL \(step, privacy: .public) failed for device \(targetID): status=\(status)")
            if let unit { AudioComponentInstanceDispose(unit) }
            lastSelectionError = hasInputDevice(deviceID) ? MicStreamer.StartError.unavailable : MicStreamer.StartError.noInputDevice
        }

        var desc = AudioComponentDescription(
            componentType: kAudioUnitType_Output,
            componentSubType: kAudioUnitSubType_HALOutput,
            componentManufacturer: kAudioUnitManufacturer_Apple,
            componentFlags: 0,
            componentFlagsMask: 0
        )
        guard let component = AudioComponentFindNext(nil, &desc) else {
            recordFailure("findHALOutput", kAudioUnitErr_InvalidProperty)
            return
        }
        var instance: AudioComponentInstance?
        let newStatus = AudioComponentInstanceNew(component, &instance)
        guard newStatus == noErr, let unit = instance else {
            recordFailure("AudioComponentInstanceNew", newStatus)
            return
        }

        // Enable input on bus 1 and disable output on bus 0 before binding the
        // device so CoreAudio never creates a CADefaultDeviceAggregate.
        var enableInput: UInt32 = 1
        var disableOutput: UInt32 = 0
        var status = AudioUnitSetProperty(unit, kAudioOutputUnitProperty_EnableIO,
                                          kAudioUnitScope_Input, 1, &enableInput,
                                          UInt32(MemoryLayout<UInt32>.size))
        guard status == noErr else { recordFailure("enableInput", status, dispose: unit); return }

        status = AudioUnitSetProperty(unit, kAudioOutputUnitProperty_EnableIO,
                                      kAudioUnitScope_Output, 0, &disableOutput,
                                      UInt32(MemoryLayout<UInt32>.size))
        guard status == noErr else { recordFailure("disableOutput", status, dispose: unit); return }

        var device = targetID
        status = AudioUnitSetProperty(unit, kAudioOutputUnitProperty_CurrentDevice,
                                      kAudioUnitScope_Global, 0, &device,
                                      UInt32(MemoryLayout<UInt32>.size))
        guard status == noErr else { recordFailure("setCurrentDevice", status, dispose: unit); return }

        var hwASBD = AudioStreamBasicDescription()
        var asbdSize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        status = AudioUnitGetProperty(unit, kAudioUnitProperty_StreamFormat,
                                      kAudioUnitScope_Input, 1, &hwASBD, &asbdSize)
        guard status == noErr, hwASBD.mSampleRate > 0, hwASBD.mChannelsPerFrame > 0 else {
            recordFailure("getInputStreamFormat", status, dispose: unit)
            return
        }

        let preferredLayout = Self.preferredInputChannelLayout(targetID)
        guard let clientFormat = Self.makeClientFormat(
            sampleRate: hwASBD.mSampleRate,
            channels: hwASBD.mChannelsPerFrame,
            preferredLayout: preferredLayout
        ) else {
            recordFailure("makeClientFormat", kAudioUnitErr_FormatNotSupported, dispose: unit)
            return
        }

        var clientASBD = clientFormat.streamDescription.pointee
        status = AudioUnitSetProperty(unit, kAudioUnitProperty_StreamFormat,
                                      kAudioUnitScope_Output, 1, &clientASBD,
                                      UInt32(MemoryLayout<AudioStreamBasicDescription>.size))
        guard status == noErr else { recordFailure("setClientStreamFormat", status, dispose: unit); return }

        var unitMaxFrames: UInt32 = 0
        var maxFramesSize = UInt32(MemoryLayout<UInt32>.size)
        _ = AudioUnitGetProperty(unit, kAudioUnitProperty_MaximumFramesPerSlice,
                                 kAudioUnitScope_Global, 0, &unitMaxFrames, &maxFramesSize)
        let hwBufferFrames = CoreAudioInputs.bufferFrameSize(targetID) ?? 0
        var maxFrames = max(4096, max(unitMaxFrames, hwBufferFrames))
        _ = AudioUnitSetProperty(unit, kAudioUnitProperty_MaximumFramesPerSlice,
                                 kAudioUnitScope_Global, 0, &maxFrames,
                                 UInt32(MemoryLayout<UInt32>.size))

        staged = StagedUnit(
            unit: unit,
            deviceID: targetID,
            followingDefault: followingDefault,
            format: clientFormat,
            inputChannels: inputChannels(targetID),
            maxFrames: maxFrames
        )
    }

    func tapFormat() -> AVAudioFormat {
        staged?.format ?? AVAudioFormat()
    }

    /// Thread-safe live CoreAudio hardware route check that never touches `staged`.
    func liveRouteMatches(preferredDeviceID: UInt32?, sampleRate: Double, channels: AVAudioChannelCount) -> Bool {
        guard let snapshot = listenerLock.withLock({ routeSnapshot }), !snapshot.renderFailed else {
            return false
        }
        guard case .resolved(let liveDeviceID, let liveFollowingDefault) = Self.resolveDevice(
            preferred: preferredDeviceID,
            inputChannels: inputChannels,
            defaultDeviceID: defaultDeviceID
        ) else {
            return false
        }
        guard liveDeviceID == snapshot.deviceID,
              liveFollowingDefault == snapshot.followingDefault,
              isDeviceAlive(liveDeviceID),
              let liveRate = nominalSampleRate(liveDeviceID),
              abs(liveRate - sampleRate) <= 1.0,
              abs(liveRate - snapshot.sampleRate) <= 1.0 else {
            return false
        }
        // Compare total HAL input stream channels against the bound snapshot
        // (matching `shouldRebuild(.streamConfigurationChanged)`), rather than
        // AUHAL client `channels`, because multi-stream interfaces can expose
        // more total stream channels than the bound client format.
        let liveChannels = inputChannels(liveDeviceID)
        return liveChannels > 0 && liveChannels == snapshot.inputChannels
    }

    func installTap(format: AVAudioFormat, handler: @escaping (AVAudioPCMBuffer) -> Void) throws {
        guard format.sampleRate > 0, format.channelCount > 0 else {
            throw lastSelectionError ?? MicStreamer.StartError.noInputDevice
        }
        guard let staged else {
            throw lastSelectionError ?? (hasInputDevice(lastDeviceID) ? MicStreamer.StartError.unavailable : MicStreamer.StartError.noInputDevice)
        }
        let token: UInt64 = listenerLock.withLock {
            listenerGeneration &+= 1
            pendingRebuildWork?.cancel()
            pendingRebuildWork = nil
            // Bind route metadata before AudioOutputUnitStart so early render
            // failures arriving before start() returns are never dropped.
            routeSnapshot = RouteSnapshot(
                deviceID: staged.deviceID,
                followingDefault: staged.followingDefault,
                sampleRate: staged.format.sampleRate,
                inputChannels: staged.inputChannels
            )
            return listenerGeneration
        }
        let captureQueue = DispatchQueue(label: "com.starixs.StarDive.mic-capture", qos: .userInteractive)
        let context = CoreAudioRenderContext(
            unit: staged.unit,
            format: format,
            maxFrames: staged.maxFrames,
            captureQueue: captureQueue,
            handler: handler,
            onRenderFailure: { [weak self] status in
                self?.handleRenderFailure(status: status, token: token)
            }
        )
        renderContext = context
        activeCaptureQueue = captureQueue
        var callback = AURenderCallbackStruct(
            inputProc: coreAudioInputRenderCallback,
            inputProcRefCon: Unmanaged.passUnretained(context).toOpaque()
        )
        var status = AudioUnitSetProperty(staged.unit, kAudioOutputUnitProperty_SetInputCallback,
                                          kAudioUnitScope_Global, 0, &callback,
                                          UInt32(MemoryLayout<AURenderCallbackStruct>.size))
        if status != noErr {
            Self.log.error("AUHAL setInputCallback failed for device \(staged.deviceID): status=\(status)")
            teardownUnit()
            throw hasInputDevice(lastDeviceID) ? MicStreamer.StartError.unavailable : MicStreamer.StartError.noInputDevice
        }
        status = AudioUnitInitialize(staged.unit)
        if status != noErr {
            Self.log.error("AUHAL AudioUnitInitialize failed for device \(staged.deviceID): status=\(status)")
            teardownUnit()
            throw hasInputDevice(lastDeviceID) ? MicStreamer.StartError.unavailable : MicStreamer.StartError.noInputDevice
        }
        initialized = true
    }

    func start() throws {
        guard let staged, initialized else {
            throw lastSelectionError ?? (hasInputDevice(lastDeviceID) ? MicStreamer.StartError.unavailable : MicStreamer.StartError.noInputDevice)
        }
        let status = AudioOutputUnitStart(staged.unit)
        if status != noErr {
            Self.log.error("AUHAL AudioOutputUnitStart failed for device \(staged.deviceID): status=\(status)")
            teardownUnit()
            throw hasInputDevice(lastDeviceID) ? MicStreamer.StartError.unavailable : MicStreamer.StartError.noInputDevice
        }
        unitRunning = true
        installRouteListeners(for: staged)
        Self.log.info("AUHAL started: device=\(staged.deviceID) followDefault=\(staged.followingDefault) rate=\(staged.format.sampleRate, format: .fixed(precision: 0)) ch=\(staged.format.channelCount)")
    }

    func stop() {
        teardownUnit()
    }

    func removeTap() {
        teardownUnit()
    }

    func discardPendingCapture() {
        renderContext?.discardPending()
    }

    func isListenerTokenCurrent(_ token: UInt64) -> Bool {
        listenerLock.withLock { listenerGeneration == token }
    }

    static func listenerRemovedOrGone(_ status: OSStatus) -> Bool {
        status == noErr
            || status == kAudioHardwareBadObjectError
            || status == kAudioHardwareBadDeviceError
            || status == kAudioHardwareUnknownPropertyError
    }

    /// Registers a CoreAudio HAL property listener block bound to `listenerQueue`
    /// and retains the exact heap-copied Objective-C block object token for
    /// symmetric removal so CoreAudio + libdispatch ARC manage in-flight callback lifetimes.
    @discardableResult
    func registerHALListener(
        objectID: AudioObjectID,
        address: AudioObjectPropertyAddress,
        change: InputRouteChange,
        token: UInt64
    ) -> Bool {
        let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            self?.handleHALNotification(change: change, token: token)
        }
        var mutableAddress = address
        let (status, blockToken) = addPropertyListener(objectID, &mutableAddress, listenerQueue, block)
        guard status == noErr, let blockToken else {
            return false
        }
        let listener = InstalledListener(objectID: objectID, address: mutableAddress, blockToken: blockToken)
        let stale: Bool = listenerLock.withLock {
            guard listenerGeneration == token else { return true }
            installedListeners.append(listener)
            return false
        }
        if stale {
            var addr = mutableAddress
            let removeStatus = removePropertyListener(objectID, &addr, listenerQueue, blockToken)
            if !Self.listenerRemovedOrGone(removeStatus) {
                Self.log.error("HAL listener rollback removal failed (status=\(removeStatus)); keeping listener retained for retry")
                listenerLock.withLock { installedListeners.append(listener) }
            }
            return false
        }
        return true
    }

    private func installRouteListeners(for unit: StagedUnit) {
        installRouteListeners(
            deviceID: unit.deviceID,
            followingDefault: unit.followingDefault,
            sampleRate: unit.format.sampleRate,
            inputChannels: unit.inputChannels
        )
    }

    func installRouteListeners(
        deviceID: UInt32,
        followingDefault: Bool,
        sampleRate: Double,
        inputChannels inputChannelsCount: Int
    ) {
        let token: UInt64 = listenerLock.withLock {
            if routeSnapshot == nil {
                routeSnapshot = RouteSnapshot(
                    deviceID: deviceID,
                    followingDefault: followingDefault,
                    sampleRate: sampleRate,
                    inputChannels: inputChannelsCount
                )
            }
            return listenerGeneration
        }

        registerHALListener(
            objectID: deviceID,
            address: AudioObjectPropertyAddress(
                mSelector: kAudioDevicePropertyDeviceIsAlive,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            ),
            change: .deviceAliveChanged,
            token: token
        )
        registerHALListener(
            objectID: deviceID,
            address: AudioObjectPropertyAddress(
                mSelector: kAudioDevicePropertyNominalSampleRate,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            ),
            change: .sampleRateChanged,
            token: token
        )
        registerHALListener(
            objectID: deviceID,
            address: AudioObjectPropertyAddress(
                mSelector: kAudioDevicePropertyStreamConfiguration,
                mScope: kAudioDevicePropertyScopeInput,
                mElement: kAudioObjectPropertyElementMain
            ),
            change: .streamConfigurationChanged,
            token: token
        )
        if followingDefault {
            registerHALListener(
                objectID: AudioObjectID(kAudioObjectSystemObject),
                address: AudioObjectPropertyAddress(
                    mSelector: kAudioHardwarePropertyDefaultInputDevice,
                    mScope: kAudioObjectPropertyScopeGlobal,
                    mElement: kAudioObjectPropertyElementMain
                ),
                change: .defaultInputChanged,
                token: token
            )
        }

        // Re-check live HAL state immediately after installing listeners so any
        // route/rate shift during AudioOutputUnitStart (e.g. Bluetooth HFP) is not missed.
        if let drift = Self.detectRouteDrift(
            boundDeviceID: deviceID,
            followingDefault: followingDefault,
            boundSampleRate: sampleRate,
            boundChannels: inputChannelsCount,
            isAlive: isDeviceAlive,
            inputChannels: inputChannels,
            nominalSampleRate: nominalSampleRate,
            defaultDeviceID: defaultDeviceID
        ) {
            Self.log.info("HAL input route drifted before listeners completed: \(String(describing: drift), privacy: .public) device=\(deviceID)")
            listenerQueue.async { [weak self] in
                self?.handleHALNotification(change: drift, token: token)
            }
        }
    }

    func handleHALNotification(change: InputRouteChange, token: UInt64) {
        let snapshot: RouteSnapshot? = listenerLock.withLock {
            guard listenerGeneration == token else { return nil }
            return routeSnapshot
        }
        guard let snapshot else { return }
        guard Self.shouldRebuild(
            change: change,
            boundDeviceID: snapshot.deviceID,
            followingDefault: snapshot.followingDefault,
            boundSampleRate: snapshot.sampleRate,
            boundChannels: snapshot.inputChannels,
            isAlive: isDeviceAlive,
            inputChannels: inputChannels,
            nominalSampleRate: nominalSampleRate,
            defaultDeviceID: defaultDeviceID
        ) else {
            return
        }
        Self.log.info("HAL input route change detected: \(String(describing: change), privacy: .public) device=\(snapshot.deviceID)")
        let work = DispatchWorkItem { [weak self] in
            guard let self else { return }
            let callbacks: (guarded: ((@escaping () -> Bool) -> Void)?, plain: (() -> Void)?)? = self.listenerLock.withLock {
                guard self.listenerGeneration == token else { return nil }
                self.pendingRebuildWork = nil
                return (self._onGuardedConfigurationChange, self._onConfigurationChange)
            }
            guard let callbacks else { return }
            if let guarded = callbacks.guarded {
                guarded { [weak self] in self?.isListenerTokenCurrent(token) ?? false }
            } else {
                callbacks.plain?()
            }
        }
        let scheduled = listenerLock.withLock { () -> Bool in
            guard listenerGeneration == token else { return false }
            pendingRebuildWork?.cancel()
            pendingRebuildWork = work
            return true
        }
        if scheduled {
            listenerQueue.asyncAfter(deadline: .now() + Self.routeCoalesceDelay, execute: work)
        }
    }

    func handleRenderFailure(status: OSStatus, token: UInt64) {
        // Hop immediately off captureQueue so device inspection and callback
        // delivery never run or release the backend synchronously on captureQueue.
        listenerQueue.async { [weak self] in
            guard let self else { return }
            let info: (deviceID: UInt32, preferred: UInt32?)? = self.listenerLock.withLock {
                guard self.listenerGeneration == token, let route = self.routeSnapshot else { return nil }
                self.routeSnapshot?.renderFailed = true
                return (route.deviceID, self._lastDeviceID)
            }
            guard let info else { return }
            let available = self.hasInputDevice(info.preferred)
            let now = self.clockNow()
            enum Action {
                case none
                case recover(guarded: ((@escaping () -> Bool) -> Void)?, plain: (() -> Void)?)
                case fail(error: Error, callback: ((Error, @escaping () -> Bool) -> Void)?)
            }
            let action: Action = self.listenerLock.withLock {
                guard self.listenerGeneration == token else { return .none }
                self.pendingRebuildWork?.cancel()
                self.pendingRebuildWork = nil
                let hasRecoveryCallback = self._onGuardedConfigurationChange != nil || self._onConfigurationChange != nil
                if available && hasRecoveryCallback && now - self.lastRenderRecoveryAt >= self.renderFailureRecoveryCooldown {
                    self.lastRenderRecoveryAt = now
                    return .recover(guarded: self._onGuardedConfigurationChange, plain: self._onConfigurationChange)
                }
                let error: Error = available ? MicStreamer.StartError.unavailable : MicStreamer.StartError.noInputDevice
                return .fail(error: error, callback: self._onRuntimeFailure)
            }
            switch action {
            case .none:
                return
            case .recover(let guarded, let plain):
                Self.log.warning("AUHAL persistent render failure on device \(info.deviceID) (status=\(status)); attempting route self-healing")
                if let guarded {
                    guarded { [weak self] in self?.isListenerTokenCurrent(token) ?? false }
                } else {
                    plain?()
                }
            case .fail(let error, let callback):
                Self.log.error("AUHAL persistent render failure on device \(info.deviceID): status=\(status)")
                callback?(error) { [weak self] in
                    self?.isListenerTokenCurrent(token) ?? false
                }
            }
        }
    }

    func removeRouteListeners() {
        let listeners: [InstalledListener] = listenerLock.withLock {
            listenerGeneration &+= 1
            routeSnapshot = nil
            pendingRebuildWork?.cancel()
            pendingRebuildWork = nil
            defer { installedListeners.removeAll() }
            return installedListeners
        }
        var retainedForRetry: [InstalledListener] = []
        for var listener in listeners {
            let status = removePropertyListener(listener.objectID, &listener.address, listenerQueue, listener.blockToken)
            if !Self.listenerRemovedOrGone(status) {
                Self.log.error("HAL listener removal failed (status=\(status)); retaining listener for retry")
                retainedForRetry.append(listener)
            }
        }
        if !retainedForRetry.isEmpty {
            listenerLock.withLock {
                installedListeners.append(contentsOf: retainedForRetry)
            }
        }
    }

    private func teardownUnit() {
        removeRouteListeners()
        if let unit = staged?.unit {
            staged = nil
            if unitRunning {
                unitRunning = false
                AudioOutputUnitStop(unit)
            }
            if initialized {
                initialized = false
                AudioUnitUninitialize(unit)
            }
            AudioComponentInstanceDispose(unit)
        } else {
            unitRunning = false
            initialized = false
        }
        if let context = renderContext {
            renderContext = nil
            activeCaptureQueue = nil
            context.stopAndDrain()
        } else if let queue = activeCaptureQueue {
            activeCaptureQueue = nil
            queue.sync {}
        }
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
    let onFailure: ((Error) -> Void)?
    private var converter: PCMConverter?
    private var chunker = PCMChunker()
    private var cancelled = false

    // An engine may deliver a buffer before start() returns. Hold its value
    // until success, so a failed attempt never publishes audio on a retry.
    private typealias Batch = (level: Double, packets: [Data])
    private var starting: [Batch]? = []

    init(format: AVAudioFormat, output: DispatchQueue, onLevel: ((Double) -> Void)?,
         onChunk: ((Data) -> Void)?, onFailure: ((Error) -> Void)?) {
        converter = PCMConverter(from: format)
        self.output = output
        self.onLevel = onLevel
        self.onChunk = onChunk
        self.onFailure = onFailure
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
    private static let log = Logger(subsystem: "com.starixs.StarDive", category: "Audio")
    private let backend: any AudioInputBackend
    private let lifecycle = NSLock()
    private let state = NSLock()
    private let outputQueue = DispatchQueue(label: "com.starixs.StarDive.mic-output")
    private let recoveryQueue = DispatchQueue(label: "com.starixs.StarDive.mic-recovery")
    private var recording: MicRecording?
    private var terminalFailure: Error?
    private var pendingFailure: Error?
    private var activeFailureHandler: ((Error) -> Void)?
    private var _wantRunning = false
    private var isStarting = false
    private var isRebuilding = false
    private var pendingConfigChange = false
    private var activeRoute: (deviceID: UInt32?, sampleRate: Double, channels: AVAudioChannelCount)?
    private var lastRebuildFinishedAt: TimeInterval = -.infinity
    private var routeChangeGeneration: UInt64 = 0
    private var routeChangeWork: DispatchWorkItem?
    private var _onChunk: ((Data) -> Void)?
    private var _onLevel: ((Double) -> Void)?
    private var _onFailure: ((Error) -> Void)?
    private var _deviceID: UInt32?

    /// Debounce window before rebuilding on route changes so Bluetooth A2DP<->HFP
    /// bursts coalesce into one rebuild. Injectable for tests.
    var routeChangeDebounceDelay: TimeInterval = 0.18
    /// Initial exponential-backoff retry delay when transient hardware/format errors
    /// occur during route switch (e.g. `sampleRate == 0` in Bluetooth HFP handoff).
    var routeChangeRetryBaseDelay: TimeInterval = 0.2
    /// Post-rebuild quiet window to ignore trailing self-triggered notifications
    /// when device & format still match the active stream.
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
    public var lastFailure: Error? { state.withLock { terminalFailure } }
    public var onChunk: ((Data) -> Void)? {
        get { state.withLock { _onChunk } }
        set { state.withLock { _onChunk = newValue } }
    }
    public var onLevel: ((Double) -> Void)? {
        get { state.withLock { _onLevel } }
        set { state.withLock { _onLevel = newValue } }
    }
    public var onFailure: ((Error) -> Void)? {
        get { state.withLock { _onFailure } }
        set { state.withLock { _onFailure = newValue } }
    }
    public var deviceID: UInt32? {
        get { state.withLock { _deviceID } }
        set { state.withLock { _deviceID = newValue } }
    }
    public var hasInputDevice: Bool { backend.hasInputDevice(deviceID) }

    public convenience init() { self.init(backend: CoreAudioInputBackend()) }
    init(backend: any AudioInputBackend) {
        self.backend = backend
        self.backend.onConfigurationChange = { [weak self] in
            self?.scheduleConfigurationChange()
        }
        self.backend.onGuardedConfigurationChange = { [weak self] isValid in
            self?.scheduleConfigurationChange(ifValid: isValid)
        }
        self.backend.onRuntimeFailure = { [weak self] error, isValid in
            self?.handleRuntimeFailure(error, ifValid: isValid)
        }
    }

    deinit {
        backend.onConfigurationChange = nil
        backend.onGuardedConfigurationChange = nil
        backend.onRuntimeFailure = nil
        state.withLock {
            _wantRunning = false
            isStarting = false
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
        var followUpGeneration: UInt64?
        try lifecycle.withLock {
            guard !running else { return }
            state.withLock {
                terminalFailure = nil
                pendingFailure = nil
            }
            try Self.requireAccess(backend.permission, request: backend.requestAccess)
            let devID = deviceID
            guard backend.hasInputDevice(devID) else { throw StartError.noInputDevice }
            backend.selectDevice(devID)
            let format = backend.tapFormat()
            guard format.sampleRate > 0, format.channelCount > 0 else {
                throw backend.lastSelectionError ?? StartError.noInputDevice
            }
            let (levelCb, chunkCb, failureCb): (((Double) -> Void)?, ((Data) -> Void)?, ((Error) -> Void)?) = state.withLock {
                isStarting = true
                pendingConfigChange = false
                return (_onLevel, _onChunk, _onFailure)
            }
            defer {
                state.withLock {
                    if isStarting {
                        isStarting = false
                        pendingConfigChange = false
                    }
                }
            }
            let current = MicRecording(format: format, output: outputQueue, onLevel: levelCb, onChunk: chunkCb, onFailure: failureCb)
            try backend.installTap(format: format) { [weak current] in current?.receive($0) }
            do {
                try backend.start()
            } catch {
                // No started() call, so any early samples are discarded along
                // with this recording. Free bus 0 for a subsequent attempt.
                current.cancel()
                backend.removeTap()
                Self.log.error("mic start failed: \(String(describing: error), privacy: .public)")
                throw error
            }
            let (pendingGeneration, currentDev): (UInt64?, UInt32?) = state.withLock {
                isStarting = false
                routeChangeWork?.cancel()
                routeChangeWork = nil
                routeChangeGeneration &+= 1
                isRebuilding = false
                let pending = pendingConfigChange
                pendingConfigChange = false
                activeRoute = (devID, format.sampleRate, format.channelCount)
                lastRebuildFinishedAt = -.infinity
                activeFailureHandler = failureCb
                _wantRunning = true
                recording = current
                return (pending ? routeChangeGeneration : nil, _deviceID)
            }
            current.started()
            if let pendingGeneration,
               currentDev != devID || !backend.liveRouteMatches(preferredDeviceID: currentDev,
                                                               sampleRate: format.sampleRate,
                                                               channels: format.channelCount) {
                followUpGeneration = pendingGeneration
            }
        }
        if let followUpGeneration {
            scheduleConfigurationChange(expectedGeneration: followUpGeneration)
        }
    }

    /// Debounced entry point triggered by hardware route notifications.
    /// Coalesces rapid Bluetooth A2DP<->HFP transition bursts and suppresses
    /// self-triggered notifications emitted while rebuilding.
    func scheduleConfigurationChange(expectedGeneration: UInt64? = nil, ifValid: @escaping () -> Bool = { true }) {
        enum Decision {
            case ignore
            case checkQuietWindow(
                active: (deviceID: UInt32?, sampleRate: Double, channels: AVAudioChannelCount),
                currentDev: UInt32?,
                initialGen: UInt64
            )
            case schedule(DispatchWorkItem)
        }
        let now = clockNow()
        let first: Decision = state.withLock {
            // A deferred check belongs to the tap that observed it. A newer
            // recording or a newer recovery may have won after lifecycle unlocked.
            if let expectedGeneration, expectedGeneration != routeChangeGeneration { return .ignore }
            // Re-check token validity inside `state` (global order: lifecycle > state > listenerLock)
            // so a stale stream notification cannot observe or mutate a newer stream's state.
            guard ifValid() else { return .ignore }
            if isStarting || isRebuilding {
                pendingConfigChange = true
                return .ignore
            }
            guard _wantRunning else { return .ignore }
            if recording != nil, let active = activeRoute, now - lastRebuildFinishedAt < selfNotificationQuietWindow {
                return .checkQuietWindow(active: active, currentDev: _deviceID, initialGen: routeChangeGeneration)
            }
            routeChangeWork?.cancel()
            routeChangeGeneration &+= 1
            let gen = routeChangeGeneration
            let work = DispatchWorkItem { [weak self] in
                self?.recoverConfiguration(generation: gen, attempt: 0, ifValid: ifValid)
            }
            routeChangeWork = work
            return .schedule(work)
        }
        let work: DispatchWorkItem
        switch first {
        case .ignore:
            return
        case .checkQuietWindow(let active, let currentDev, let initialGen):
            let stillMatches = (currentDev == active.deviceID)
                && backend.liveRouteMatches(preferredDeviceID: currentDev,
                                            sampleRate: active.sampleRate,
                                            channels: active.channels)
            if stillMatches { return }
            let next: DispatchWorkItem? = state.withLock {
                guard ifValid(), routeChangeGeneration == initialGen else { return nil }
                if isStarting || isRebuilding {
                    pendingConfigChange = true
                    return nil
                }
                guard _wantRunning else { return nil }
                routeChangeWork?.cancel()
                routeChangeGeneration &+= 1
                let gen = routeChangeGeneration
                let w = DispatchWorkItem { [weak self] in
                    self?.recoverConfiguration(generation: gen, attempt: 0, ifValid: ifValid)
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

    /// Rebuilds the input capture and converter seamlessly when CoreAudio changes
    /// hardware route or sample rate (e.g. AirPods HFP switch or USB mic hot-plug).
    /// Performs the initial attempt immediately and schedules bounded exponential
    /// backoff retries if the hardware is still in a transient transition state.
    public func handleConfigurationChange() {
        handleConfigurationChange(ifValid: { true })
    }

    func handleConfigurationChange(ifValid: @escaping () -> Bool) {
        let gen: UInt64? = state.withLock {
            guard ifValid(), _wantRunning else { return nil }
            routeChangeWork?.cancel()
            routeChangeWork = nil
            pendingConfigChange = false
            routeChangeGeneration &+= 1
            return routeChangeGeneration
        }
        guard let gen else { return }
        logger.log(.audio, "audio input configuration change rebuild requested")
        recoverConfiguration(generation: gen, attempt: 0, ifValid: ifValid)
    }

    private func recoverConfiguration(generation: UInt64, attempt: Int, ifValid: @escaping () -> Bool) {
        var shouldTriggerFollowUp = false
        let terminalReport: (handler: ((Error) -> Void)?, error: Error)? = lifecycle.withLock {
            // `ifValid` guards only the initial entry (attempt 0) against a stale
            // listener token from a previous stream. Once attempt 0 tears down the
            // old backend, `listenerGeneration` advances; retries are authoritatively
            // guarded by `_wantRunning && routeChangeGeneration == generation`.
            guard attempt > 0 || ifValid() else { return nil }
            let (shouldRun, previous, devID, levelCb, chunkCb, boundFailure): (Bool, MicRecording?, UInt32?, ((Double) -> Void)?, ((Data) -> Void)?, ((Error) -> Void)?) = state.withLock {
                guard _wantRunning, routeChangeGeneration == generation else {
                    return (false, nil, nil, nil, nil, nil)
                }
                isRebuilding = true
                pendingConfigChange = false
                let prev = recording
                recording = nil
                activeRoute = nil
                let failureCb = prev?.onFailure ?? activeFailureHandler
                return (true, prev, _deviceID, _onLevel, _onChunk, failureCb)
            }
            guard shouldRun else { return nil }
            defer { state.withLock { isRebuilding = false } }

            if let previous {
                previous.cancel()
                backend.stop()
                backend.removeTap()
            }
            func failPermanently(_ error: Error, reason: String) -> (handler: ((Error) -> Void)?, error: Error) {
                state.withLock {
                    _wantRunning = false
                    pendingFailure = nil
                    terminalFailure = error
                    routeChangeWork?.cancel()
                    routeChangeWork = nil
                    activeFailureHandler = nil
                }
                Self.log.error("mic route rebuild failed permanently: \(reason, privacy: .public)")
                return (boundFailure, error)
            }
            func retryOrFail(_ error: Error, reason: String) -> (handler: ((Error) -> Void)?, error: Error)? {
                if scheduleRetryIfAllowed(generation: generation, attempt: attempt, error: error, reason: reason) {
                    return nil
                }
                return failPermanently(error, reason: reason)
            }

            guard backend.permission == .authorized else {
                logger.log(.audio, level: .warning, "audio input rebuild aborted: microphone permission not authorized")
                return failPermanently(StartError.permission, reason: "permission_denied")
            }
            guard backend.hasInputDevice(devID) else {
                return retryOrFail(StartError.noInputDevice, reason: "no_input_device")
            }
            backend.selectDevice(devID)
            let format = backend.tapFormat()
            guard format.sampleRate > 0, format.channelCount > 0 else {
                let err = backend.lastSelectionError ?? StartError.noInputDevice
                return retryOrFail(err, reason: "invalid_format(rate=\(Int(format.sampleRate)),ch=\(format.channelCount))")
            }
            let fresh = MicRecording(format: format, output: outputQueue, onLevel: levelCb, onChunk: chunkCb, onFailure: boundFailure)
            do {
                try backend.installTap(format: format) { [weak fresh] in fresh?.receive($0) }
                try backend.start()
            } catch {
                fresh.cancel()
                backend.stop()
                backend.removeTap()
                return retryOrFail(error, reason: "start_error(\(error.localizedDescription))")
            }
            let (committed, hadPending, currentDev): (Bool, Bool, UInt32?) = state.withLock {
                isRebuilding = false
                guard _wantRunning, routeChangeGeneration == generation else {
                    pendingConfigChange = false
                    return (false, false, _deviceID)
                }
                recording = fresh
                pendingFailure = nil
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
                return nil
            }
            // Start buffered delivery inside `lifecycle` so a concurrent `stop()`
            // cannot race `fresh.started()` against `MicRecording.finish()`.
            fresh.started()
            logger.log(.audio, "audio input rebuilt after route change attempt=\(attempt) rate=\(Int(format.sampleRate)) ch=\(format.channelCount)")
            Self.log.info("mic route rebuild succeeded: attempt=\(attempt) rate=\(format.sampleRate, format: .fixed(precision: 0)) ch=\(format.channelCount)")
            if hadPending {
                shouldTriggerFollowUp = (currentDev != devID)
                    || !backend.liveRouteMatches(preferredDeviceID: currentDev,
                                                 sampleRate: format.sampleRate,
                                                 channels: format.channelCount)
            }
            return nil
        }
        if let terminalReport {
            terminalReport.handler?(terminalReport.error)
        } else if shouldTriggerFollowUp {
            scheduleConfigurationChange(expectedGeneration: generation)
        }
    }

    private func scheduleRetryIfAllowed(
        generation: UInt64,
        attempt: Int,
        error: Error,
        reason: String
    ) -> Bool {
        let nextAttempt = attempt + 1
        guard nextAttempt <= maxRouteChangeRetries else {
            logger.log(.audio, level: .error, "audio input route recovery failed after \(attempt) retries reason=\(reason)")
            return false
        }
        let delay = routeChangeRetryBaseDelay * pow(2.0, Double(attempt))
        let item: DispatchWorkItem? = state.withLock {
            guard _wantRunning, routeChangeGeneration == generation else { return nil }
            pendingFailure = error
            let work = DispatchWorkItem { [weak self] in
                self?.recoverConfiguration(generation: generation, attempt: nextAttempt, ifValid: { true })
            }
            routeChangeWork = work
            return work
        }
        guard let item else { return true }
        logger.log(.audio, level: .warning, "audio input route recovery retry \(nextAttempt)/\(maxRouteChangeRetries) in \(Int((delay * 1000).rounded()))ms reason=\(reason)")
        scheduleRecovery(delay, item)
        return true
    }

    func handleRuntimeFailure(_ error: Error, ifValid: () -> Bool = { true }) {
        let boundFailure: ((Error) -> Void)? = lifecycle.withLock {
            guard ifValid() else { return nil }
            let (previous, failureCb): (MicRecording?, ((Error) -> Void)?) = state.withLock {
                guard recording != nil || _wantRunning else { return (nil, nil) }
                let prev = recording
                let cb = prev?.onFailure ?? activeFailureHandler
                recording = nil
                _wantRunning = false
                isStarting = false
                isRebuilding = false
                pendingConfigChange = false
                activeRoute = nil
                pendingFailure = nil
                terminalFailure = error
                activeFailureHandler = nil
                routeChangeGeneration &+= 1
                routeChangeWork?.cancel()
                routeChangeWork = nil
                return (prev, cb)
            }
            guard previous != nil || failureCb != nil else { return nil }
            previous?.cancel()
            backend.stop()
            backend.removeTap()
            logger.log(.audio, level: .error, "audio input runtime failure: \(String(describing: error))")
            Self.log.error("mic runtime failure: \(String(describing: error), privacy: .public)")
            return failureCb
        }
        boundFailure?(error)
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
        let current: MicRecording? = lifecycle.withLock {
            guard let rec = state.withLock({ recording }) else { return nil }
            backend.discardPendingCapture()
            return rec
        }
        current?.discardPendingAudio()
    }

    public func stop() {
        let current: MicRecording? = lifecycle.withLock {
            let rec = state.withLock { () -> MicRecording? in
                if recording == nil, terminalFailure == nil, let pendingFailure {
                    terminalFailure = pendingFailure
                }
                _wantRunning = false
                isStarting = false
                isRebuilding = false
                pendingConfigChange = false
                pendingFailure = nil
                activeRoute = nil
                activeFailureHandler = nil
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
