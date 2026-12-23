import Foundation
import Testing
@testable import FreefallClient
import FreefallCore

/// Synthetic discovery and failure callbacks. Never ask macOS to enumerate screen content.
@MainActor
@Suite struct CaptureStartTests {
    @Test func automaticCaptureCannotPromptBeforeDiscovery() async {
        for mode in [CaptureMode.screen, .app] {
            var config = SessionConfig()
            config.captureMode = mode
            config.sharedDisplayID = 7
            if mode == .app { config.targetApp = "FixtureApp" }
            config.capture.preflight = { false }
            config.capture.discover = {
                Issue.record("ScreenCaptureKit discovery can prompt")
                throw ScreenCaptureInterruption.permission
            }
            let session = ClientSession(config: config)
            defer { session.close() }
            // A frame from the old stream cannot authorize its replacement.
            session.noteScreenFrame()
            session.captureRestarts = 1
            var errors: [ErrorEvent] = []
            session.events.error = { errors.append($0) }
            let reason: ScreenCaptureInterruption = await withCheckedContinuation { done in
                session.events.captureInterrupted = { done.resume(returning: $0) }
                session.startCapture()
            }
            #expect(reason == .permission)
            #expect(errors == [ErrorEvent(code: "capture_start", message: "Check Screen Recording permission")])
            #expect(!session.capturing && session.captureRestart == nil && session.appObservers.isEmpty)
        }
    }

    @Test func matchingServerTextCannotRaiseALocalPermissionEvent() {
        let session = ClientSession(config: SessionConfig())
        var errors: [ErrorEvent] = []
        session.events.error = { errors.append($0) }
        session.events.captureInterrupted = { _ in Issue.record("Remote error treated as local permission state") }
        let message = ScreenCapturer.needsScreenRecording
        let data: JSONValue = ["code": .string("capture_start"), "message": .string(message)]
        session.handle(Envelope(type: EventType.error, ts: 0, data: data))
        #expect(errors == [ErrorEvent(code: "capture_start", message: message)])
    }

    @Test func linkedDiscoveryChecksPermissionBeforeRequestingAnyScreen() async {
        var options = CaptureOptions()
        options.preflight = { false }
        options.discover = {
            Issue.record("Linked discovery can prompt")
            throw ScreenCaptureInterruption.permission
        }
        let group = LinkedDisplayCapture(LinkedDisplayTests.selection, options: options, clock: SessionClock())
        group.inventory = { LinkedDisplayTests.layout }
        let failure: String = await withCheckedContinuation { done in
            group.onFailure = { done.resume(returning: $0) }
            group.start()
        }
        #expect(failure == "screen_recording")
        #expect(group.stream.stopped && group.active == nil)
    }

    @Test func screenChoiceOverridesPointerButNotAppCapture() {
        var config = SessionConfig()
        config.captureEnabled = false
        config.captureMode = .screen
        config.sharedDisplayID = 123456
        #expect(ClientSession(config: config).configCapture().displayID == 123456)
        config.captureMode = .app
        config.capture.displayID = 7654
        config.targetApp = "FixtureApp"
        let options = ClientSession(config: config).configCapture()
        #expect(options.displayID == 7654 && options.guardsFrames)
    }

    @Test func reportsOneActionableErrorPerFailureAndAllowsRetry() {
        var config = SessionConfig()
        config.captureMode = .app
        config.targetApp = "PrivateTestTarget"
        let session = ClientSession(config: config)
        let source = ScreenCapturer(options: session.configCapture(), clock: session.clock) { _ in }
        session.capturer = source
        session.capturing = true
        var errors: [ErrorEvent] = []
        var logs: [String] = []
        session.events.error = { errors.append($0) }
        session.events.log = { logs.append($0) }
        let refused = NSError(domain: "StarDive", code: 2, userInfo: [NSLocalizedDescriptionKey: "PrivateTestTarget"])
        session.captureStartFailed(source, error: refused, permitted: false)
        session.captureStartFailed(source, error: refused, permitted: false)
        #expect(!session.capturing)
        #expect(errors == [ErrorEvent(code: "capture_start", message: "Check Screen Recording permission")])
        // Once permission is missing, a late failure from the retired source
        // cannot replace the reason. An explicit retry uses a fresh source.
        session.captureStartFailed(source, error: refused, permitted: true)
        #expect(errors.count == 1)
        let retry = session.newCapturer()
        session.capturer = retry
        session.captureStartFailed(retry, error: refused, permitted: true)
        #expect(errors.last?.message == "Show the shared app's window")
        #expect(!logs.joined().contains("PrivateTestTarget"))
        #expect(session.configCapture().mode == .app)
        #expect(session.configCapture().targetApp == config.targetApp)
    }

    @Test func distinguishesMissingSelectionFromOtherCaptureFailures() {
        var config = SessionConfig()
        config.captureMode = .app
        let session = ClientSession(config: config)
        let source = ScreenCapturer(options: session.configCapture(), clock: session.clock) { _ in }
        session.capturer = source
        var errors: [String] = []
        session.events.error = { errors.append($0.message) }
        session.captureStartFailed(source, error: NSError(domain: "StarDive", code: 2), permitted: true)
        session.captureStartFailed(source, error: NSError(domain: "Different", code: 2), permitted: true)
        #expect(errors == ["Choose an app to share", "Screen capture failed. Try reconnecting."])
        #expect(session.configCapture().mode == .app && session.configCapture().targetApp == nil)
    }

    @Test func ignoresLateFailureAfterReplacementOrClose() {
        let session = ClientSession(config: SessionConfig())
        let old = ScreenCapturer(options: CaptureOptions(), clock: session.clock) { _ in }
        let current = ScreenCapturer(options: CaptureOptions(), clock: session.clock) { _ in }
        session.capturer = current
        session.capturing = true
        var errors: [ErrorEvent] = []
        session.events.error = { errors.append($0) }
        let failure = NSError(domain: "Test", code: 1)
        session.captureStartFailed(old, error: failure, permitted: false)
        #expect(session.capturing && errors.isEmpty)
        session.close()
        session.captureStartFailed(current, error: failure, permitted: true)
        #expect(session.capturing && errors.isEmpty)
    }
}

/// No capturer, permission query, window or run-loop timer.
@Suite struct PermissionFrameEvidenceTests {
    let date = Date(timeIntervalSince1970: 1_000)

    func recent(_ evidence: PermissionFrameEvidence, now: Double = 11, wallAge: Double = 1,
                connected: Bool = true, capturing: Bool = true, stopped: Bool = false, held: Bool = false,
                bound: Bool = true, frameTime: Double = 10, seq: UInt32 = 7, display: UInt32? = 2,
                foreground: UInt32? = nil, linkedReady: Bool = false) -> Bool {
        var history = FrameHistory()
        history.record(seq: 7, ts: frameTime, changedRect: [])
        return evidence.recent(now: now, date: date.addingTimeInterval(wallAge), connected: connected,
                               capturing: capturing, stopped: stopped, held: held, bound: bound,
                               frame: history.latest, seq: seq, display: display,
                               foreground: foreground, linkedReady: linkedReady) != nil
    }

    @Test func aFrameNeedsBothClocksAndTheCurrentCapture() {
        var e = PermissionFrameEvidence()
        e.reset(at: 1)
        #expect(!recent(e))
        e.record(seq: 7, captured: 10, received: date)
        #expect(recent(e, now: 15, wallAge: 5))
        #expect(!recent(e, now: 15.01))
        #expect(!recent(e, wallAge: 600))  // asleep while uptime barely moved
        #expect(!recent(e, wallAge: -1))
        #expect(!recent(e, now: 9))
        #expect(!recent(e, connected: false))
        #expect(!recent(e, capturing: false))
        #expect(!recent(e, stopped: true))
        #expect(!recent(e, held: true))
        #expect(!recent(e, bound: false))
        #expect(!recent(e, seq: 8))
        #expect(!recent(e, display: nil))
        e.record(seq: 7, captured: 3, received: date)
        #expect(!recent(e))  // an old frame delivered just now
    }

    @Test func retriesAndResumesDiscardEarlierFrames() {
        var e = PermissionFrameEvidence()
        for start in [1.0, 12.0, 23.0] {
            let sent = start + 1
            e.reset(at: start)
            #expect(!recent(e, now: sent, frameTime: sent))
            e.record(seq: 7, captured: start, received: date)
            #expect(!recent(e, now: sent, frameTime: sent))
            e.record(seq: 7, captured: sent, received: date)
            #expect(recent(e, now: sent, frameTime: sent))
        }
    }

    @Test func onlyTheActiveInputDisplayCanSupplyLinkedEvidence() {
        var e = PermissionFrameEvidence()
        e.reset(at: 1)
        e.record(seq: 7, captured: 10, received: date)
        #expect(recent(e, foreground: 2, linkedReady: true))
        #expect(!recent(e, foreground: 3, linkedReady: true))
        #expect(!recent(e, foreground: 2, linkedReady: false))
        #expect(!recent(e, now: 15.01, foreground: 2, linkedReady: true))
    }
}
