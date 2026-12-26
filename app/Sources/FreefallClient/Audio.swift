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

/// Real-time AUHAL render bridge: renders hardware input frames into preallocated
/// non-interleaved Float32 scratch buffers and hands copies to a serial capture
/// queue so CoreAudio's IO thread never blocks on locks or sample-rate conversion.
private final class CoreAudioRenderContext {
    let unit: AudioComponentInstance
    let format: AVAudioFormat
    let channelCount: Int
    let maxFrames: UInt32
    let captureQueue: DispatchQueue
    let handler: (AVAudioPCMBuffer) -> Void

    private let scratchChannels: [UnsafeMutablePointer<Float>]
    private let bufferListStorage: UnsafeMutableAudioBufferListPointer

    init(unit: AudioComponentInstance, format: AVAudioFormat, maxFrames: UInt32,
         captureQueue: DispatchQueue, handler: @escaping (AVAudioPCMBuffer) -> Void) {
        let channels = Int(format.channelCount)
        let capacity = max(4096, maxFrames)
        self.unit = unit
        self.format = format
        self.channelCount = channels
        self.maxFrames = capacity
        self.captureQueue = captureQueue
        self.handler = handler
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
    }

    deinit {
        for ptr in scratchChannels { ptr.deallocate() }
        free(bufferListStorage.unsafeMutablePointer)
    }

    func render(
        ioActionFlags: UnsafeMutablePointer<AudioUnitRenderActionFlags>,
        inTimeStamp: UnsafePointer<AudioTimeStamp>,
        inBusNumber: UInt32,
        inNumberFrames: UInt32
    ) -> OSStatus {
        guard inNumberFrames > 0, channelCount > 0 else { return noErr }
        let frames = Int(inNumberFrames)
        let bytesPerChannel = frames * MemoryLayout<Float>.size

        if inNumberFrames <= maxFrames {
            for ch in 0..<channelCount {
                bufferListStorage[ch].mNumberChannels = 1
                bufferListStorage[ch].mDataByteSize = UInt32(bytesPerChannel)
                bufferListStorage[ch].mData = UnsafeMutableRawPointer(scratchChannels[ch])
            }
            let status = AudioUnitRender(unit, ioActionFlags, inTimeStamp, inBusNumber,
                                         inNumberFrames, bufferListStorage.unsafeMutablePointer)
            guard status == noErr else { return status }
            let renderedBytes = min(bytesPerChannel, Int(bufferListStorage[0].mDataByteSize))
            let renderedFrames = renderedBytes / MemoryLayout<Float>.size
            guard renderedFrames > 0 else { return noErr }
            enqueue(channels: scratchChannels, frames: renderedFrames)
            return noErr
        }

        let tempChannels = (0..<channelCount).map { _ in UnsafeMutablePointer<Float>.allocate(capacity: frames) }
        let tempList = AudioBufferList.allocate(maximumBuffers: channelCount)
        defer {
            for ptr in tempChannels { ptr.deallocate() }
            free(tempList.unsafeMutablePointer)
        }
        for ch in 0..<channelCount {
            tempList[ch] = AudioBuffer(
                mNumberChannels: 1,
                mDataByteSize: UInt32(bytesPerChannel),
                mData: UnsafeMutableRawPointer(tempChannels[ch])
            )
        }
        let status = AudioUnitRender(unit, ioActionFlags, inTimeStamp, inBusNumber,
                                     inNumberFrames, tempList.unsafeMutablePointer)
        guard status == noErr else { return status }
        let renderedBytes = min(bytesPerChannel, Int(tempList[0].mDataByteSize))
        let renderedFrames = renderedBytes / MemoryLayout<Float>.size
        guard renderedFrames > 0 else { return noErr }
        enqueue(channels: tempChannels, frames: renderedFrames)
        return noErr
    }

    private func enqueue(channels: [UnsafeMutablePointer<Float>], frames: Int) {
        let count = channelCount
        let format = self.format
        let handler = self.handler
        let bytesPerChannel = frames * MemoryLayout<Float>.size
        var copy = Data(count: bytesPerChannel * count)
        copy.withUnsafeMutableBytes { raw in
            guard let base = raw.baseAddress else { return }
            for ch in 0..<count {
                memcpy(base.advanced(by: ch * bytesPerChannel), channels[ch], bytesPerChannel)
            }
        }
        captureQueue.async {
            guard let pcm = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(frames)),
                  let dst = pcm.floatChannelData else { return }
            pcm.frameLength = AVAudioFrameCount(frames)
            copy.withUnsafeBytes { raw in
                guard let base = raw.baseAddress else { return }
                for ch in 0..<count {
                    memcpy(dst[ch], base.advanced(by: ch * bytesPerChannel), bytesPerChannel)
                }
            }
            handler(pcm)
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

    private struct InstalledListener {
        let objectID: AudioObjectID
        var address: AudioObjectPropertyAddress
        let block: AudioObjectPropertyListenerBlock
    }

    private let inputChannels: (UInt32) -> Int
    private let defaultDeviceID: () -> UInt32?
    private let isDeviceAlive: (UInt32) -> Bool
    private let nominalSampleRate: (UInt32) -> Double?
    private let listenerQueue = DispatchQueue(label: "com.starixs.StarDive.mic-route", qos: .userInitiated)
    private let listenerLock = NSLock()
    private var listenerGeneration: UInt64 = 0
    private var installedListeners: [InstalledListener] = []
    private var pendingRebuildWork: DispatchWorkItem?

    private var lastDeviceID: UInt32?
    private var staged: StagedUnit?
    private var renderContext: CoreAudioRenderContext?
    private var activeCaptureQueue: DispatchQueue?
    private var initialized = false
    private var unitRunning = false

    var onConfigurationChange: (() -> Void)?
    var permission: AVAuthorizationStatus { MicStreamer.permission }
    func requestAccess() { AVCaptureDevice.requestAccess(for: .audio) { _ in } }

    init(
        inputChannels: @escaping (UInt32) -> Int = CoreAudioInputs.inputChannels,
        defaultDeviceID: @escaping () -> UInt32? = CoreAudioInputs.defaultInputDeviceID,
        isDeviceAlive: @escaping (UInt32) -> Bool = CoreAudioInputs.isDeviceAlive,
        nominalSampleRate: @escaping (UInt32) -> Double? = CoreAudioInputs.nominalSampleRate
    ) {
        self.inputChannels = inputChannels
        self.defaultDeviceID = defaultDeviceID
        self.isDeviceAlive = isDeviceAlive
        self.nominalSampleRate = nominalSampleRate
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
        guard case .resolved(let targetID, let followingDefault) = Self.resolveDevice(
            preferred: deviceID,
            inputChannels: inputChannels,
            defaultDeviceID: defaultDeviceID
        ) else {
            Self.log.error("selectDevice failed: no available input device")
            return
        }

        var desc = AudioComponentDescription(
            componentType: kAudioUnitType_Output,
            componentSubType: kAudioUnitSubType_HALOutput,
            componentManufacturer: kAudioUnitManufacturer_Apple,
            componentFlags: 0,
            componentFlagsMask: 0
        )
        guard let component = AudioComponentFindNext(nil, &desc) else {
            Self.log.error("selectDevice failed: HALOutput audio component not found")
            return
        }
        var instance: AudioComponentInstance?
        let newStatus = AudioComponentInstanceNew(component, &instance)
        guard newStatus == noErr, let unit = instance else {
            Self.log.error("AudioComponentInstanceNew failed: status=\(newStatus)")
            return
        }

        func fail(_ step: String, _ status: OSStatus) {
            Self.log.error("AUHAL \(step, privacy: .public) failed for device \(targetID): status=\(status)")
            AudioComponentInstanceDispose(unit)
        }

        // Enable input on bus 1 and disable output on bus 0 before binding the
        // device so CoreAudio never creates a CADefaultDeviceAggregate.
        var enableInput: UInt32 = 1
        var disableOutput: UInt32 = 0
        var status = AudioUnitSetProperty(unit, kAudioOutputUnitProperty_EnableIO,
                                          kAudioUnitScope_Input, 1, &enableInput,
                                          UInt32(MemoryLayout<UInt32>.size))
        guard status == noErr else { fail("enableInput", status); return }

        status = AudioUnitSetProperty(unit, kAudioOutputUnitProperty_EnableIO,
                                      kAudioUnitScope_Output, 0, &disableOutput,
                                      UInt32(MemoryLayout<UInt32>.size))
        guard status == noErr else { fail("disableOutput", status); return }

        var device = targetID
        status = AudioUnitSetProperty(unit, kAudioOutputUnitProperty_CurrentDevice,
                                      kAudioUnitScope_Global, 0, &device,
                                      UInt32(MemoryLayout<UInt32>.size))
        guard status == noErr else { fail("setCurrentDevice", status); return }

        var hwASBD = AudioStreamBasicDescription()
        var asbdSize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        status = AudioUnitGetProperty(unit, kAudioUnitProperty_StreamFormat,
                                      kAudioUnitScope_Input, 1, &hwASBD, &asbdSize)
        guard status == noErr, hwASBD.mSampleRate > 0, hwASBD.mChannelsPerFrame > 0 else {
            fail("getInputStreamFormat", status)
            return
        }

        let preferredLayout = Self.preferredInputChannelLayout(targetID)
        guard let clientFormat = Self.makeClientFormat(
            sampleRate: hwASBD.mSampleRate,
            channels: hwASBD.mChannelsPerFrame,
            preferredLayout: preferredLayout
        ) else {
            fail("makeClientFormat", kAudioUnitErr_FormatNotSupported)
            return
        }

        var clientASBD = clientFormat.streamDescription.pointee
        status = AudioUnitSetProperty(unit, kAudioUnitProperty_StreamFormat,
                                      kAudioUnitScope_Output, 1, &clientASBD,
                                      UInt32(MemoryLayout<AudioStreamBasicDescription>.size))
        guard status == noErr else { fail("setClientStreamFormat", status); return }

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
            throw MicStreamer.StartError.noInputDevice
        }
        guard let staged else {
            throw hasInputDevice(lastDeviceID) ? MicStreamer.StartError.unavailable : MicStreamer.StartError.noInputDevice
        }
        let captureQueue = DispatchQueue(label: "com.starixs.StarDive.mic-capture", qos: .userInteractive)
        let context = CoreAudioRenderContext(
            unit: staged.unit,
            format: format,
            maxFrames: staged.maxFrames,
            captureQueue: captureQueue,
            handler: handler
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
            throw hasInputDevice(lastDeviceID) ? MicStreamer.StartError.unavailable : MicStreamer.StartError.noInputDevice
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

    private func installRouteListeners(for unit: StagedUnit) {
        let token: UInt64 = listenerLock.withLock {
            listenerGeneration &+= 1
            pendingRebuildWork?.cancel()
            pendingRebuildWork = nil
            return listenerGeneration
        }

        let boundDeviceID = unit.deviceID
        let followingDefault = unit.followingDefault
        let boundSampleRate = unit.format.sampleRate
        let boundChannels = unit.inputChannels

        func add(objectID: AudioObjectID, address: AudioObjectPropertyAddress, change: InputRouteChange) {
            var mutableAddress = address
            let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
                self?.handleHALNotification(
                    change: change,
                    token: token,
                    boundDeviceID: boundDeviceID,
                    followingDefault: followingDefault,
                    boundSampleRate: boundSampleRate,
                    boundChannels: boundChannels
                )
            }
            let status = AudioObjectAddPropertyListenerBlock(objectID, &mutableAddress, listenerQueue, block)
            guard status == noErr else { return }
            let stale: Bool = listenerLock.withLock {
                guard listenerGeneration == token else { return true }
                installedListeners.append(InstalledListener(objectID: objectID, address: mutableAddress, block: block))
                return false
            }
            if stale {
                var addr = mutableAddress
                AudioObjectRemovePropertyListenerBlock(objectID, &addr, listenerQueue, block)
            }
        }

        add(
            objectID: boundDeviceID,
            address: AudioObjectPropertyAddress(
                mSelector: kAudioDevicePropertyDeviceIsAlive,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            ),
            change: .deviceAliveChanged
        )
        add(
            objectID: boundDeviceID,
            address: AudioObjectPropertyAddress(
                mSelector: kAudioDevicePropertyNominalSampleRate,
                mScope: kAudioObjectPropertyScopeGlobal,
                mElement: kAudioObjectPropertyElementMain
            ),
            change: .sampleRateChanged
        )
        add(
            objectID: boundDeviceID,
            address: AudioObjectPropertyAddress(
                mSelector: kAudioDevicePropertyStreamConfiguration,
                mScope: kAudioDevicePropertyScopeInput,
                mElement: kAudioObjectPropertyElementMain
            ),
            change: .streamConfigurationChanged
        )
        if followingDefault {
            add(
                objectID: AudioObjectID(kAudioObjectSystemObject),
                address: AudioObjectPropertyAddress(
                    mSelector: kAudioHardwarePropertyDefaultInputDevice,
                    mScope: kAudioObjectPropertyScopeGlobal,
                    mElement: kAudioObjectPropertyElementMain
                ),
                change: .defaultInputChanged
            )
        }
    }

    private func handleHALNotification(
        change: InputRouteChange,
        token: UInt64,
        boundDeviceID: UInt32,
        followingDefault: Bool,
        boundSampleRate: Double,
        boundChannels: Int
    ) {
        let stillCurrent = listenerLock.withLock { listenerGeneration == token }
        guard stillCurrent else { return }
        guard Self.shouldRebuild(
            change: change,
            boundDeviceID: boundDeviceID,
            followingDefault: followingDefault,
            boundSampleRate: boundSampleRate,
            boundChannels: boundChannels,
            isAlive: isDeviceAlive,
            inputChannels: inputChannels,
            nominalSampleRate: nominalSampleRate,
            defaultDeviceID: defaultDeviceID
        ) else {
            return
        }
        Self.log.info("HAL input route change detected: \(String(describing: change), privacy: .public) device=\(boundDeviceID)")
        let work = DispatchWorkItem { [weak self] in
            guard let self else { return }
            let valid = self.listenerLock.withLock { () -> Bool in
                guard self.listenerGeneration == token else { return false }
                self.pendingRebuildWork = nil
                return true
            }
            guard valid else { return }
            self.onConfigurationChange?()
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

    private func removeRouteListeners() {
        let listeners: [InstalledListener] = listenerLock.withLock {
            listenerGeneration &+= 1
            pendingRebuildWork?.cancel()
            pendingRebuildWork = nil
            defer { installedListeners.removeAll() }
            return installedListeners
        }
        for var listener in listeners {
            AudioObjectRemovePropertyListenerBlock(listener.objectID, &listener.address, listenerQueue, listener.block)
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
        if let queue = activeCaptureQueue {
            activeCaptureQueue = nil
            queue.sync {}
        }
        renderContext = nil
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
    private static let log = Logger(subsystem: "com.starixs.StarDive", category: "Audio")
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

    public convenience init() { self.init(backend: CoreAudioInputBackend()) }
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
            Self.log.error("mic start failed: \(String(describing: error), privacy: .public)")
            throw error
        }
        state.withLock { recording = current }
        current.started()
    }

    /// Rebuilds the input capture and converter seamlessly when CoreAudio changes
    /// hardware route or sample rate (e.g. AirPods HFP switch or USB mic hot-plug).
    public func handleConfigurationChange() {
        let failure: Error? = lifecycle.withLock {
            let previous = state.withLock { () -> MicRecording? in
                defer { recording = nil }
                return recording
            }
            guard let previous else { return nil }
            previous.cancel()
            backend.stop()
            backend.removeTap()
            guard backend.permission == .authorized else {
                Self.log.error("mic route rebuild aborted: permission=\(self.backend.permission.rawValue)")
                return StartError.permission
            }
            guard backend.hasInputDevice(deviceID) else {
                Self.log.error("mic route rebuild aborted: no input device")
                return StartError.noInputDevice
            }
            backend.selectDevice(deviceID)
            let format = backend.tapFormat()
            guard format.sampleRate > 0, format.channelCount > 0 else {
                Self.log.error("mic route rebuild aborted: invalid format")
                return StartError.noInputDevice
            }
            let fresh = MicRecording(format: format, onLevel: onLevel, onChunk: onChunk)
            do {
                try backend.installTap(format: format) { [weak fresh] in fresh?.receive($0) }
                try backend.start()
            } catch {
                backend.removeTap()
                Self.log.error("mic route rebuild failed: \(String(describing: error), privacy: .public)")
                return error
            }
            state.withLock { recording = fresh }
            fresh.started()
            Self.log.info("mic route rebuild succeeded: rate=\(format.sampleRate, format: .fixed(precision: 0)) ch=\(format.channelCount)")
            return nil
        }
        if let failure {
            onFailure?(failure)
        }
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
