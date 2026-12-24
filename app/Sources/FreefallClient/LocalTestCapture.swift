import Foundation
import FreefallCore

/// Owned by the manual local recorder. No session, transport or listening state.
@MainActor
public final class LocalTestCapture {
    private let onPCM: @Sendable (Data) -> Void
    private let onFrame: @Sendable (CapturedFrame) -> Void
    private let onIssue: @Sendable (String) -> Void
    private let clock = SessionClock()
    private var run: UUID?
    private var source: ScreenCapturer?
    private var frameEpoch = UUID()
    private var audio: AudioTap?
    private var monitor: Task<Void, Never>?
    private var retriedMic = false

    var mic: any MicrophoneStreaming = MicStreamer()
    var resolveDevice: (UInt32?) -> UInt32? = { preferred in
        guard let preferred else { return CoreAudioInputs.defaultInputDeviceID() }
        return CoreAudioInputs.inputChannels(preferred) > 0 ? preferred : nil
    }
    var screens = Displays.all
    var begin: @MainActor (ScreenCapturer) async throws -> Void = { try await $0.start() }

    /// onPCM runs inline on the microphone output queue. Keep it nonblocking.
    public init(onPCM: @escaping @Sendable (Data) -> Void,
                onFrame: @escaping @Sendable (CapturedFrame) -> Void,
                onIssue: @escaping @Sendable (String) -> Void) {
        self.onPCM = onPCM
        self.onFrame = onFrame
        self.onIssue = onIssue
    }

    private enum ScopeError: LocalizedError {
        case multiple, missingApp, changed
        var errorDescription: String? {
            switch self {
            case .multiple: return "本地录制暂不支持多屏共享，请选择一个屏幕。"
            case .missingApp: return "请先选择要录制的应用。"
            case .changed: return "共享目标已变化，请重新选择录制范围。"
            }
        }
    }

    private func options(_ config: SessionConfig) throws -> CaptureOptions? {
        guard config.captureEnabled else { return nil }
        guard config.linkedDisplays == nil else { throw ScopeError.multiple }
        var o = config.capture
        o.mode = config.captureMode
        o.targetApp = o.targetApp ?? config.targetApp
        switch o.mode {
        case .app:
            guard let target = o.targetApp, !target.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            else { throw ScopeError.missingApp }
        case .screen:
            o.displayID = config.sharedDisplayID ?? source?.options.displayID
                ?? Displays.containing(Displays.pointer)?.id ?? o.displayID
        }
        return o
    }

    public func start(config: SessionConfig, deviceID: UInt32?) async throws {
        guard run == nil else { return }
        let scope = try options(config)
        let id = UUID()
        run = id
        mic.deviceID = deviceID
        retriedMic = false
        do {
            try startMic()
            monitor = Task { [weak self] in
                while !Task.isCancelled {
                    do { try await Task.sleep(nanoseconds: 1_000_000_000) } catch { return }
                    guard let self, self.run == id else { return }
                    self.checkAudio(now: self.clock.now())
                }
            }
            if let scope { try await open(scope) }
            guard run == id else { throw CancellationError() }
            try Task.checkCancellation()
        } catch {
            if run == id { stop() }
            throw error
        }
    }

    // A tap owns its watch and serializes delivery with retirement. Only
    // recovery notifications need to wait for the main actor.
    private final class AudioTap: @unchecked Sendable {
        private let lock = NSRecursiveLock()
        private var watch = MicrophoneAudioWatch()

        init(now: Double) { watch.start(now: now) }

        func receive(_ data: Data, now: Double, deliver: (Data) -> Void) -> Bool {
            lock.withLock {
                guard watch.isActive else { return false }
                let recovered = watch.pcm(now: now)
                deliver(data)
                return recovered
            }
        }

        func check(now: Double) -> Bool { lock.withLock { watch.check(now: now) } }
        func stop() { lock.withLock { watch.stop() } }
    }

    private func startMic() throws {
        guard let device = resolveDevice(mic.deviceID) else { throw MicStreamer.StartError.noInputDevice }
        mic.deviceID = device
        let tap = AudioTap(now: clock.now())
        audio = tap
        mic.onChunk = { [weak self, clock, onPCM] data in
            guard tap.receive(data, now: clock.now(), deliver: onPCM) else { return }
            DispatchQueue.main.async {
                guard let self, self.audio === tap else { return }
                self.onIssue("麦克风录制已恢复。")
            }
        }
        do { try mic.start() }
        catch {
            tap.stop()
            audio = nil
            throw error
        }
    }

    func checkAudio(now: TimeInterval) {
        guard audio?.check(now: now) == true else { return }
        guard !retriedMic else { onIssue("麦克风持续无数据，请检查设备并重新开启录制。"); return }
        retriedMic = true
        audio?.stop()
        audio = nil
        mic.stop()
        do {
            try startMic()
            onIssue("麦克风数据中断，已重启原输入，请检查录音。")
        } catch {
            onIssue("麦克风重启失败，请检查设备和权限。画面录制不受影响。")
        }
    }

    deinit {
        audio?.stop()
        monitor?.cancel()
        source?.stop()
        if run != nil { mic.stop() }
    }

    public func pauseFrames() {
        frameEpoch = UUID()
        source?.stop()
        source = nil
    }

    public func stop() {
        guard run != nil else { return }
        run = nil
        audio?.stop()
        audio = nil
        pauseFrames()
        monitor?.cancel()
        monitor = nil
        mic.onChunk = nil
        mic.stop()
    }

    public func changeScope(_ config: SessionConfig) async {
        guard run != nil else { return }
        let scope = Result { try options(config) }
        pauseFrames()
        do {
            if let o = try scope.get() { try await open(o) }
        } catch {
            onIssue("本地画面录制已暂停。\(error.localizedDescription)")
        }
    }

    private func open(_ options: CaptureOptions, retry: Bool = true) async throws {
        let epoch = UUID()
        frameEpoch = epoch
        let c = ScreenCapturer(options: options, clock: clock) { [weak self] frame in
            DispatchQueue.main.async {
                guard let self, self.frameEpoch == epoch, let current = self.source, !current.stopped else { return }
                let active = self.screens()
                guard let display = active.first(where: { $0.id == frame.display.id }),
                      ScreenCapturer.validRegion(frame.display, capturedOn: display, active: active),
                      options.mode == .app ? current.bound != nil :
                        (options.displayID == display.id && frame.display == display) else {
                    self.pauseFrames()
                    self.onIssue(ScopeError.changed.localizedDescription)
                    return
                }
                self.onFrame(frame)
            }
        }
        source = c
        c.onError = { [weak self, weak c] message in
            DispatchQueue.main.async {
                guard let self, let c, self.source === c else { return }
                if c.stopped { self.pauseFrames() }
                self.onIssue(message)
            }
        }
        c.onStop = { [weak self, weak c] error in
            Task { @MainActor in
                guard let self, let c, self.source === c else { return }
                self.pauseFrames()
                if let reason = ScreenCaptureInterruption.reason(for: error) {
                    self.onIssue(reason.message)
                    return
                }
                guard retry else {
                    self.onIssue("画面录制再次中断，请重新选择共享范围。")
                    return
                }
                var pinned = options
                if options.mode == .app {
                    guard let id = c.bound else { self.onIssue(ScopeError.changed.localizedDescription); return }
                    pinned.targetApp = String(id.pid)
                    pinned.requiredProcess = id
                }
                let paused = self.frameEpoch
                self.onIssue("画面录制中断，正在尝试恢复原共享目标。")
                guard self.frameEpoch == paused else { return }
                do { try await self.open(pinned, retry: false) }
                catch { self.onIssue("画面恢复失败，请重新选择共享范围。") }
            }
        }
        do {
            try await begin(c)
        } catch {
            guard source === c else { return }
            pauseFrames()
            throw error
        }
    }
}
