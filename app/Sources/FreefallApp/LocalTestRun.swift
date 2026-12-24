import Foundation
import FreefallClient
import FreefallCore

/// One explicit click owns this capture. A service connection can contribute
/// an episode, but neither a connection nor a Live stream owns the recorder.
@MainActor protocol TestCaptureSource: AnyObject {
    func start(config: SessionConfig, deviceID: UInt32?) async throws
    func changeScope(_ config: SessionConfig) async
    func pauseFrames()
    func stop()
}

extension LocalTestCapture: TestCaptureSource {}

final class LocalTestRun {
    let id: UUID
    let started = Date()
    let archive: LocalTestArchive
    let capture: any TestCaptureSource
    var scopeRevision = 0
    var wantsFirstStream = true
    var preparation: Task<Void, Never>?
    var lastScope: TestScope?
    var pointerDisplay: UInt32?

    init(id: UUID, archive: LocalTestArchive, capture: any TestCaptureSource) {
        self.id = id
        self.archive = archive
        self.capture = capture
    }

    // Only link an ID acknowledged by the current, verified brain. Never
    // discover episodes by scanning other recordings or comparing dates.
    func changed(from previous: SkydiveReplay, to next: SkydiveReplay) {
        guard previous != next else { return }
        switch next {
        case .recording(let episode):
            archive.link(episode.id)
        case .unconfirmed:
            archive.event("disconnect", detail: "本机服务未确认或连接中断，请检查该段模型记录。")
        case .closing, .ready:
            if case .recording = previous { archive.event("stop", detail: "监听结束，本机继续录制") }
        default: break
        }
    }

    func elapsed(at date: Date = Date()) -> String {
        let seconds = max(0, Int(date.timeIntervalSince(started)))
        return String(format: "%02d:%02d", seconds / 60, seconds % 60)
    }
}

struct TestScope: Equatable {
    let mode: CaptureMode
    let display: UInt32?
    let app: String?
    let includeOwnWindows: Bool
}

extension AppState {
    var testScope: TestScope? {
        guard canAccessSkydiveReplay, !needsTarget, linkedDisplays == nil, disclosureAccepted else { return nil }
        return TestScope(mode: captureMode, display: captureMode == .screen ? sharedDisplayID : nil,
                         app: captureMode == .app ? sharedApp : nil, includeOwnWindows: letModelSeeFreefall)
    }

    /// Use the same selection and masking as the desktop service. The
    /// recorder never needs the service URL, credentials or input rights.
    func configureShare(_ config: inout SessionConfig) {
        config.captureMode = captureMode
        config.sharedDisplayID = sharedDisplayID
        config.linkedDisplays = captureMode == .screen ? linkedDisplays : nil
        if let run = testRun, captureMode == .screen, sharedDisplayID == nil, testScope != nil {
            if run.pointerDisplay == nil {
                run.pointerDisplay = session?.pinDisplayForRecording()
                    ?? Displays.containing(Displays.pointer)?.id ?? config.capture.displayID
            }
            config.sharedDisplayID = run.pointerDisplay
        }
        config.targetApp = captureMode == .app ? sharedApp : nil
        config.captureEnabled = disclosureAccepted
        config.capture.includeOwnWindows = letModelSeeFreefall
    }

    func refreshTestScope() {
        guard let run = testRun, run.lastScope != testScope else { return }
        MainActor.assumeIsolated {
            run.capture.pauseFrames()
            run.scopeRevision += 1
            let revision = run.scopeRevision
            if captureMode != .screen || sharedDisplayID != nil { run.pointerDisplay = nil }
            run.lastScope = testScope
            guard testScope != nil else {
                run.archive.event("hold", detail: "已暂停画面，待确认单屏或应用。麦克风仍在本机录制。")
                return
            }
            var config = SessionConfig()
            configureShare(&config)
            run.archive.event("scope", detail: "共享范围已更改")
            Task { @MainActor [weak self] in
                guard self?.testRun === run, run.scopeRevision == revision else { return }
                await run.capture.changeScope(config)
            }
        }
    }
}
