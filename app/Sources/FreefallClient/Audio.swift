import Accelerate
import AudioToolbox
import AVFoundation
import Combine
import CoreAudio
import Foundation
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
    private static let captureQueueKey = DispatchSpecificKey<UInt8>()

    private final class Slot {
        let channels: [UnsafeMutablePointer<Float>]
        var frames = 0
        var epoch: UInt64 = 0

        init(channelCount: Int, capacity: Int) {
            channels = (0..<channelCount).map { _ in
                UnsafeMutablePointer<Float>.allocate(capacity: capacity)
            }
        }

        deinit {
            for ptr in channels { ptr.deallocate() }
        }
    }

    let unit: AudioComponentInstance?
    let format: AVAudioFormat
    let channelCount: Int
    let maxFrames: UInt32
    let slotCount: Int
    let captureQueue: DispatchQueue
    let handler: (AVAudioPCMBuffer) -> Void
    private let onRenderFailure: ((OSStatus) -> Void)?

    private let scratchChannels: [UnsafeMutablePointer<Float>]
    private let bufferListStorage: UnsafeMutableAudioBufferListPointer
    private let slots: [Slot]
    private let wakeSource: DispatchSourceUserDataAdd
    private var ringLock = os_unfair_lock_s()
    private var readIndex = 0
    private var writeIndex = 0
    private var queuedCount = 0
    private var discardEpoch: UInt64 = 0
    private var consecutiveRenderErrors = 0
    private var reportedRenderFailure = false
    private var pendingRenderFailureStatus: OSStatus?
    private var sourceCancelled = false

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
        let scratch = (0..<channels).map { _ in
            UnsafeMutablePointer<Float>.allocate(capacity: Int(capacity))
        }
        self.scratchChannels = scratch
        let storage = AudioBufferList.allocate(maximumBuffers: channels)
        for ch in 0..<channels {
            storage[ch] = AudioBuffer(
                mNumberChannels: 1,
                mDataByteSize: capacity * UInt32(MemoryLayout<Float>.size),
                mData: UnsafeMutableRawPointer(scratch[ch])
            )
        }
        self.bufferListStorage = storage
        self.slots = (0..<ringSlots).map { _ in Slot(channelCount: channels, capacity: Int(capacity)) }
        captureQueue.setSpecific(key: Self.captureQueueKey, value: 1)
        let source = DispatchSource.makeUserDataAddSource(queue: captureQueue)
        self.wakeSource = source
        source.setEventHandler { [weak self] in
            self?.drainAvailable()
        }
        source.resume()
    }

    deinit {
        if !sourceCancelled {
            wakeSource.cancel()
        }
        for ptr in scratchChannels { ptr.deallocate() }
        free(bufferListStorage.unsafeMutablePointer)
    }

    func currentDiscardEpochNonBlocking() -> UInt64? {
        guard os_unfair_lock_trylock(&ringLock) else { return nil }
        let epoch = discardEpoch
        os_unfair_lock_unlock(&ringLock)
        return epoch
    }

    func render(
        ioActionFlags: UnsafeMutablePointer<AudioUnitRenderActionFlags>,
        inTimeStamp: UnsafePointer<AudioTimeStamp>,
        inBusNumber: UInt32,
        inNumberFrames: UInt32
    ) -> OSStatus {
        guard let unit, inNumberFrames > 0, channelCount > 0 else { return noErr }
        guard inNumberFrames <= maxFrames else {
            recordRenderError(kAudioUnitErr_TooManyFramesToProcess)
            return kAudioUnitErr_TooManyFramesToProcess
        }
        guard let renderEpoch = currentDiscardEpochNonBlocking() else { return noErr }
        let frames = Int(inNumberFrames)
        let bytesPerChannel = frames * MemoryLayout<Float>.size
        for ch in 0..<channelCount {
            bufferListStorage[ch].mNumberChannels = 1
            bufferListStorage[ch].mDataByteSize = UInt32(bytesPerChannel)
            bufferListStorage[ch].mData = UnsafeMutableRawPointer(scratchChannels[ch])
        }
        let status = AudioUnitRender(unit, ioActionFlags, inTimeStamp, inBusNumber,
                                     inNumberFrames, bufferListStorage.unsafeMutablePointer)
        guard status == noErr else {
            recordRenderError(status)
            return status
        }
        let renderedBytes = min(bytesPerChannel, Int(bufferListStorage[0].mDataByteSize))
        let renderedFrames = renderedBytes / MemoryLayout<Float>.size
        guard renderedFrames > 0 else { return noErr }
        consecutiveRenderErrors = 0
        enqueue(channels: scratchChannels, frames: renderedFrames, expectedEpoch: renderEpoch)
        return noErr
    }

    /// Testable entry point for pushing already-rendered non-interleaved Float32 frames.
    /// When `expectedEpoch` is supplied, frames captured before a discard boundary are dropped.
    @discardableResult
    func enqueue(channels: [UnsafeMutablePointer<Float>], frames: Int, expectedEpoch: UInt64? = nil) -> Bool {
        guard frames > 0, frames <= Int(maxFrames), channels.count == channelCount else { return false }
        let bytesPerChannel = frames * MemoryLayout<Float>.size
        guard os_unfair_lock_trylock(&ringLock) else { return false }
        if let expectedEpoch, expectedEpoch != discardEpoch {
            os_unfair_lock_unlock(&ringLock)
            return false
        }
        if queuedCount >= slotCount {
            os_unfair_lock_unlock(&ringLock)
            return false
        }
        let slot = slots[writeIndex]
        for ch in 0..<channelCount {
            memcpy(slot.channels[ch], channels[ch], bytesPerChannel)
        }
        slot.frames = frames
        slot.epoch = discardEpoch
        writeIndex = (writeIndex + 1) % slotCount
        queuedCount += 1
        os_unfair_lock_unlock(&ringLock)

        wakeSource.add(data: 1)
        return true
    }

    func recordRenderError(_ status: OSStatus) {
        consecutiveRenderErrors += 1
        guard !reportedRenderFailure, consecutiveRenderErrors >= Self.renderErrorThreshold else { return }
        guard os_unfair_lock_trylock(&ringLock) else { return }
        reportedRenderFailure = true
        pendingRenderFailureStatus = status
        os_unfair_lock_unlock(&ringLock)
        wakeSource.add(data: 1)
    }

    private func runOnCaptureQueue(_ body: () -> Void) {
        if DispatchQueue.getSpecific(key: Self.captureQueueKey) == 1 {
            body()
        } else {
            captureQueue.sync(execute: body)
        }
    }

    func discardPending() {
        os_unfair_lock_lock(&ringLock)
        discardEpoch &+= 1
        os_unfair_lock_unlock(&ringLock)
        runOnCaptureQueue {
            self.drainAvailable()
        }
    }

    func stopAndDrain() {
        runOnCaptureQueue {
            self.drainAvailable()
        }
        if !sourceCancelled {
            sourceCancelled = true
            wakeSource.cancel()
        }
    }

    private func drainAvailable() {
        while drainOne() {}
        os_unfair_lock_lock(&ringLock)
        let failureStatus = pendingRenderFailureStatus
        pendingRenderFailureStatus = nil
        os_unfair_lock_unlock(&ringLock)
        if let failureStatus {
            onRenderFailure?(failureStatus)
        }
    }

    private func drainOne() -> Bool {
        os_unfair_lock_lock(&ringLock)
        guard queuedCount > 0 else {
            os_unfair_lock_unlock(&ringLock)
            return false
        }
        let idx = readIndex
        let slot = slots[idx]
        let frames = slot.frames
        let slotEpoch = slot.epoch
        if slotEpoch != discardEpoch {
            readIndex = (readIndex + 1) % slotCount
            queuedCount -= 1
            os_unfair_lock_unlock(&ringLock)
            return true
        }
        os_unfair_lock_unlock(&ringLock)

        let bytesPerChannel = frames * MemoryLayout<Float>.size
        let pcm = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(frames))
        if let pcm, let dst = pcm.floatChannelData {
            pcm.frameLength = AVAudioFrameCount(frames)
            for ch in 0..<channelCount {
                memcpy(dst[ch], slot.channels[ch], bytesPerChannel)
            }
        }

        os_unfair_lock_lock(&ringLock)
        readIndex = (readIndex + 1) % slotCount
        queuedCount -= 1
        let stillValid = slotEpoch == discardEpoch
        os_unfair_lock_unlock(&ringLock)

        if stillValid, let pcm {
            handler(pcm)
        }
        return true
    }
}

private final class HALPropertyListenerBox {
    let objectID: AudioObjectID
    var address: AudioObjectPropertyAddress
    let change: InputRouteChange
    let token: UInt64
    let queue: DispatchQueue
    weak var backend: CoreAudioInputBackend?

    init(objectID: AudioObjectID, address: AudioObjectPropertyAddress,
         change: InputRouteChange, token: UInt64,
         queue: DispatchQueue, backend: CoreAudioInputBackend) {
        self.objectID = objectID
        self.address = address
        self.change = change
        self.token = token
        self.queue = queue
        self.backend = backend
    }
}

private func coreAudioHALPropertyListenerCallback(
    inObjectID: AudioObjectID,
    inNumberAddresses: UInt32,
    inAddresses: UnsafePointer<AudioObjectPropertyAddress>,
    inClientData: UnsafeMutableRawPointer?
) -> OSStatus {
    guard let inClientData else { return noErr }
    let box = Unmanaged<HALPropertyListenerBox>.fromOpaque(inClientData).takeUnretainedValue()
    let change = box.change
    let token = box.token
    box.queue.async { [weak backend = box.backend] in
        backend?.handleHALNotification(change: change, token: token)
    }
    return noErr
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
    }

    private struct InstalledListener {
        let objectID: AudioObjectID
        var address: AudioObjectPropertyAddress
        let refCon: UnsafeMutableRawPointer
    }

    typealias HALListenerRegister = (
        AudioObjectID,
        UnsafePointer<AudioObjectPropertyAddress>,
        AudioObjectPropertyListenerProc,
        UnsafeMutableRawPointer?
    ) -> OSStatus

    private let inputChannels: (UInt32) -> Int
    private let defaultDeviceID: () -> UInt32?
    private let isDeviceAlive: (UInt32) -> Bool
    private let nominalSampleRate: (UInt32) -> Double?
    private let addPropertyListener: HALListenerRegister
    private let removePropertyListener: HALListenerRegister
    let listenerQueue: DispatchQueue
    private let listenerLock = NSLock()
    private var listenerGeneration: UInt64 = 0
    private var routeSnapshot: RouteSnapshot?
    private var installedListeners: [InstalledListener] = []
    private var pendingRebuildWork: DispatchWorkItem?

    private var lastDeviceID: UInt32?
    private(set) var lastSelectionError: Error?
    private var staged: StagedUnit?
    private var renderContext: CoreAudioRenderContext?
    private var activeCaptureQueue: DispatchQueue?
    private var initialized = false
    private var unitRunning = false

    var onConfigurationChange: (() -> Void)?
    var onGuardedConfigurationChange: ((@escaping () -> Bool) -> Void)?
    var onRuntimeFailure: ((Error, @escaping () -> Bool) -> Void)?
    var permission: AVAuthorizationStatus { MicStreamer.permission }
    func requestAccess() { AVCaptureDevice.requestAccess(for: .audio) { _ in } }

    init(
        inputChannels: @escaping (UInt32) -> Int = CoreAudioInputs.inputChannels,
        defaultDeviceID: @escaping () -> UInt32? = CoreAudioInputs.defaultInputDeviceID,
        isDeviceAlive: @escaping (UInt32) -> Bool = CoreAudioInputs.isDeviceAlive,
        nominalSampleRate: @escaping (UInt32) -> Double? = CoreAudioInputs.nominalSampleRate,
        addPropertyListener: @escaping HALListenerRegister = AudioObjectAddPropertyListener,
        removePropertyListener: @escaping HALListenerRegister = AudioObjectRemovePropertyListener,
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

    /// Registers a CoreAudio HAL property listener using the C callback API so
    /// removal matches the exact registered `(proc, refCon)` identity without
    /// Swift-to-ObjC block bridging leaks.
    @discardableResult
    func registerHALListener(
        objectID: AudioObjectID,
        address: AudioObjectPropertyAddress,
        change: InputRouteChange,
        token: UInt64
    ) -> Bool {
        let box = HALPropertyListenerBox(
            objectID: objectID,
            address: address,
            change: change,
            token: token,
            queue: listenerQueue,
            backend: self
        )
        let refCon = Unmanaged.passRetained(box).toOpaque()
        var mutableAddress = address
        let status = addPropertyListener(objectID, &mutableAddress, coreAudioHALPropertyListenerCallback, refCon)
        guard status == noErr else {
            Unmanaged<HALPropertyListenerBox>.fromOpaque(refCon).release()
            return false
        }
        let listener = InstalledListener(objectID: objectID, address: mutableAddress, refCon: refCon)
        let stale: Bool = listenerLock.withLock {
            guard listenerGeneration == token else { return true }
            installedListeners.append(listener)
            return false
        }
        if stale {
            var addr = mutableAddress
            let removeStatus = removePropertyListener(objectID, &addr, coreAudioHALPropertyListenerCallback, refCon)
            if Self.listenerRemovedOrGone(removeStatus) {
                Unmanaged<HALPropertyListenerBox>.fromOpaque(refCon).release()
            } else {
                Self.log.error("HAL listener rollback removal failed (status=\(removeStatus)); keeping context retained for retry")
                listenerLock.withLock { installedListeners.append(listener) }
            }
            return false
        }
        return true
    }

    private func installRouteListeners(for unit: StagedUnit) {
        let token: UInt64 = listenerLock.withLock {
            if routeSnapshot == nil {
                routeSnapshot = RouteSnapshot(
                    deviceID: unit.deviceID,
                    followingDefault: unit.followingDefault,
                    sampleRate: unit.format.sampleRate,
                    inputChannels: unit.inputChannels
                )
            }
            return listenerGeneration
        }

        registerHALListener(
            objectID: unit.deviceID,
            address: AudioObjectPropertyAddress(
                mSelector: kAudioDevicePropertyDeviceIsAlive,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            ),
            change: .deviceAliveChanged,
            token: token
        )
        registerHALListener(
            objectID: unit.deviceID,
            address: AudioObjectPropertyAddress(
                mSelector: kAudioDevicePropertyNominalSampleRate,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            ),
            change: .sampleRateChanged,
            token: token
        )
        registerHALListener(
            objectID: unit.deviceID,
            address: AudioObjectPropertyAddress(
                mSelector: kAudioDevicePropertyStreamConfiguration,
                mScope: kAudioDevicePropertyScopeInput,
                mElement: kAudioObjectPropertyElementMain
            ),
            change: .streamConfigurationChanged,
            token: token
        )
        if unit.followingDefault {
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
            let valid = self.listenerLock.withLock { () -> Bool in
                guard self.listenerGeneration == token else { return false }
                self.pendingRebuildWork = nil
                return true
            }
            guard valid else { return }
            if let guarded = self.onGuardedConfigurationChange {
                guarded { [weak self] in self?.isListenerTokenCurrent(token) ?? false }
            } else {
                self.onConfigurationChange?()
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
            let deviceID: UInt32? = self.listenerLock.withLock {
                guard self.listenerGeneration == token else { return nil }
                return self.routeSnapshot?.deviceID
            }
            guard let deviceID else { return }
            Self.log.error("AUHAL persistent render failure on device \(deviceID): status=\(status)")
            let error: Error = self.hasInputDevice(self.lastDeviceID)
                ? MicStreamer.StartError.unavailable
                : MicStreamer.StartError.noInputDevice
            guard self.isListenerTokenCurrent(token) else { return }
            self.onRuntimeFailure?(error) { [weak self] in
                self?.isListenerTokenCurrent(token) ?? false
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
            let status = removePropertyListener(listener.objectID, &listener.address,
                                                coreAudioHALPropertyListenerCallback, listener.refCon)
            if Self.listenerRemovedOrGone(status) {
                Unmanaged<HALPropertyListenerBox>.fromOpaque(listener.refCon).release()
            } else {
                Self.log.error("HAL listener removal failed (status=\(status)); retaining context for retry")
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
    private let output = DispatchQueue(label: "com.starixs.StarDive.mic-output")
    private let onLevel: ((Double) -> Void)?
    private let onChunk: ((Data) -> Void)?
    let onFailure: ((Error) -> Void)?
    private var converter: PCMConverter?
    private var chunker = PCMChunker()

    // An engine may deliver a buffer before start() returns. Hold its value
    // until success, so a failed attempt never publishes audio on a retry.
    private typealias Batch = (level: Double, packets: [Data])
    private var starting: [Batch]? = []

    init(format: AVAudioFormat, onLevel: ((Double) -> Void)?, onChunk: ((Data) -> Void)?,
         onFailure: ((Error) -> Void)?) {
        converter = PCMConverter(from: format)
        self.onLevel = onLevel
        self.onChunk = onChunk
        self.onFailure = onFailure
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
    private static let log = Logger(subsystem: "com.starixs.StarDive", category: "Audio")
    private let backend: any AudioInputBackend
    private let lifecycle = NSLock()
    private let state = NSLock()
    private var recording: MicRecording?
    private var terminalFailure: Error?
    public var running: Bool { state.withLock { recording != nil } }
    public var lastFailure: Error? { state.withLock { terminalFailure } }
    public var onChunk: ((Data) -> Void)?
    public var onLevel: ((Double) -> Void)?
    public var onFailure: ((Error) -> Void)?
    public var deviceID: UInt32?
    public var hasInputDevice: Bool { backend.hasInputDevice(deviceID) }

    public convenience init() { self.init(backend: CoreAudioInputBackend()) }
    init(backend: any AudioInputBackend) {
        self.backend = backend
        self.backend.onConfigurationChange = { [weak self] in
            self?.handleConfigurationChange()
        }
        self.backend.onGuardedConfigurationChange = { [weak self] isValid in
            self?.handleConfigurationChange(ifValid: isValid)
        }
        self.backend.onRuntimeFailure = { [weak self] error, isValid in
            self?.handleRuntimeFailure(error, ifValid: isValid)
        }
    }

    deinit {
        backend.onConfigurationChange = nil
        backend.onGuardedConfigurationChange = nil
        backend.onRuntimeFailure = nil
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
        state.withLock { terminalFailure = nil }
        try Self.requireAccess(backend.permission, request: backend.requestAccess)
        guard backend.hasInputDevice(deviceID) else { throw StartError.noInputDevice }
        backend.selectDevice(deviceID)
        let format = backend.tapFormat()
        guard format.sampleRate > 0, format.channelCount > 0 else {
            throw backend.lastSelectionError ?? StartError.noInputDevice
        }
        let current = MicRecording(format: format, onLevel: onLevel, onChunk: onChunk, onFailure: onFailure)
        try backend.installTap(format: format) { [weak current] in current?.receive($0) }
        do {
            try backend.start()
        } catch {
            // No started() call, so any early samples are discarded along
            // with this recording. Free bus 0 for a subsequent attempt.
            backend.removeTap()
            Self.log.error("mic start failed: \(String(describing: error), privacy: .public)")
            throw error
        }
        state.withLock { recording = current }
        current.started()
    }

    /// Rebuilds the input capture and converter seamlessly when CoreAudio changes
    /// hardware route or sample rate (e.g. AirPods HFP switch or USB mic hot-plug).
    public func handleConfigurationChange() {
        handleConfigurationChange(ifValid: { true })
    }

    func handleConfigurationChange(ifValid: () -> Bool) {
        let report: (handler: ((Error) -> Void)?, error: Error)? = lifecycle.withLock {
            guard ifValid() else { return nil }
            let previous = state.withLock { () -> MicRecording? in
                defer { recording = nil }
                return recording
            }
            guard let previous else { return nil }
            let boundFailure = previous.onFailure
            previous.cancel()
            backend.stop()
            backend.removeTap()
            func fail(_ error: Error) -> (handler: ((Error) -> Void)?, error: Error) {
                state.withLock { terminalFailure = error }
                return (boundFailure, error)
            }
            guard backend.permission == .authorized else {
                Self.log.error("mic route rebuild aborted: permission=\(self.backend.permission.rawValue)")
                return fail(StartError.permission)
            }
            guard backend.hasInputDevice(deviceID) else {
                Self.log.error("mic route rebuild aborted: no input device")
                return fail(StartError.noInputDevice)
            }
            backend.selectDevice(deviceID)
            let format = backend.tapFormat()
            guard format.sampleRate > 0, format.channelCount > 0 else {
                let err = backend.lastSelectionError ?? StartError.noInputDevice
                Self.log.error("mic route rebuild aborted: invalid format (\(String(describing: err), privacy: .public))")
                return fail(err)
            }
            let fresh = MicRecording(format: format, onLevel: onLevel, onChunk: onChunk, onFailure: boundFailure)
            do {
                try backend.installTap(format: format) { [weak fresh] in fresh?.receive($0) }
                try backend.start()
            } catch {
                backend.removeTap()
                Self.log.error("mic route rebuild failed: \(String(describing: error), privacy: .public)")
                return fail(error)
            }
            state.withLock { recording = fresh }
            fresh.started()
            Self.log.info("mic route rebuild succeeded: rate=\(format.sampleRate, format: .fixed(precision: 0)) ch=\(format.channelCount)")
            return nil
        }
        if let report {
            report.handler?(report.error)
        }
    }

    func handleRuntimeFailure(_ error: Error, ifValid: () -> Bool = { true }) {
        let boundFailure: ((Error) -> Void)? = lifecycle.withLock {
            guard ifValid() else { return nil }
            let previous = state.withLock { () -> MicRecording? in
                defer { recording = nil }
                return recording
            }
            guard let previous else { return nil }
            state.withLock { terminalFailure = error }
            previous.cancel()
            backend.stop()
            backend.removeTap()
            Self.log.error("mic runtime failure: \(String(describing: error), privacy: .public)")
            return previous.onFailure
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
