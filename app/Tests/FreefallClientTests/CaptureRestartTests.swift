import AppKit
import Foundation
import ScreenCaptureKit
import Testing
@testable import FreefallClient
import FreefallCore

/// The system stops a running capture when its display sleeps or is replaced.
/// No screen capture or permission prompt here: only the session's response.
@MainActor
@Suite struct CaptureRestartTests {
    @Test func restartDelayDoublesUpToThirtySeconds() {
        #expect((0...6).map { ClientSession.captureRestartDelay(after: $0) } == [1, 2, 4, 8, 16, 30, 30])
    }

    @Test func restartsTheCurrentCaptureOnceAfterASystemStop() {
        let session = ClientSession(config: SessionConfig())
        let old = session.newCapturer()
        let current = session.newCapturer()
        session.capturer = current
        var logs: [String] = []
        session.events.log = { logs.append($0) }

        session.captureStopped(old)  // a capturer already replaced
        #expect(session.captureRestart == nil)

        session.captureStopped(current)
        session.captureStopped(current)  // a second report while one restart waits
        #expect(session.captureRestart != nil && session.captureRestarts == 1)
        #expect(logs == ["capture: stopped by the system; restarting in 1 s"])

        session.close()
        #expect(session.captureRestart == nil)
        session.captureStopped(current)
        #expect(session.captureRestart == nil && logs.count == 1)
    }

    /// A start that fails while restarting: SCStreamErrorDomain, as for a display that is not there.
    static let gone = NSError(domain: "SCStreamErrorDomain", code: -3815)

    @Test func aFailedRestartIsTriedAgainAndReportedOnlyAfterAboutAMinute() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        session.captureRestarts = 1  // the system stopped capture and it restarted once
        var logs: [String] = []
        var errors: [String] = []
        session.events.log = { logs.append($0) }
        session.events.error = { errors.append($0.code) }

        session.captureStartFailed(c, error: Self.gone, permitted: true)
        #expect(session.captureRestart != nil && session.captureRestarts == 2)
        #expect(logs.last == "capture: restart failed; restarting in 2 s" && errors.isEmpty)

        session.captureRestarts = 6  // about a minute of tries
        session.captureStartFailed(c, error: Self.gone, permitted: true)
        #expect(session.captureRestart != nil && errors == ["capture_start"])
        session.close()
    }

    @Test func whileTheDisplaysSleepARestartWaitsForThemToWake() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        session.captureRestarts = 1
        session.screensAsleep = true
        var logs: [String] = []
        session.events.log = { logs.append($0) }

        session.captureStartFailed(c, error: Self.gone, permitted: true)
        #expect(session.captureRestart == nil && !session.capturing)
        #expect(logs.last == "capture: waiting for the displays to wake")

        session.screensWoke()
        #expect(!session.screensAsleep && session.captureRestart != nil)
        #expect(logs.last == "capture: the displays woke; restarting in 1 s")
        session.close()
    }

    @Test func wakingDisplaysLeaveARunningCaptureAlone() {
        let session = ClientSession(config: SessionConfig())
        session.capturer = session.newCapturer()
        session.capturing = true
        session.screensWoke()  // no system stop since the last frame
        #expect(session.captureRestart == nil && session.captureRestarts == 0)
    }

    @Test func aRestartWithoutPermissionIsReportedNotRetried() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        session.captureRestarts = 1
        var errors: [String] = []
        session.events.error = { errors.append($0.code) }
        session.captureStartFailed(c, error: Self.gone, permitted: false)
        #expect(session.captureRestart == nil && errors == ["capture_start"])
    }

    @Test func userRefusalStopsPrivateWindowRetriesEvenWhenPreflightStillSaysYes() {
        var config = SessionConfig()
        config.captureMode = .app
        config.targetApp = "FixtureApp"
        let session = ClientSession(config: config)
        defer { session.close() }
        let source = session.newCapturer()
        session.capturer = source
        session.watchTargetApp()
        var errors: [ErrorEvent] = []
        session.events.error = { errors.append($0) }
        var interruptions: [ScreenCaptureInterruption] = []
        session.events.captureInterrupted = { interruptions.append($0) }
        session.captureStopped(source)
        let denied = NSError(domain: SCStreamError.errorDomain, code: -3801)
        session.captureStartFailed(source, error: denied, permitted: true)
        session.captureStopped(source, error: denied)
        session.screensWoke()
        #expect(session.captureRestart == nil && session.captureRestarts == 0)
        #expect(session.appObservers.isEmpty)
        #expect(interruptions == [.permission])
        #expect(errors == [ErrorEvent(code: "capture_start", message: "Check Screen Recording permission")])
    }

    @Test func systemStopSharingIsNotAPermissionFailureAndNeedsAnExplicitReconnect() {
        let session = ClientSession(config: SessionConfig())
        defer { session.close() }
        let old = session.newCapturer()
        let source = session.newCapturer()
        session.capturer = source
        session.capturing = true
        session.noteScreenFrame()
        var errors: [ErrorEvent] = []
        session.events.error = { errors.append($0) }
        var interruptions: [ScreenCaptureInterruption] = []
        session.events.captureInterrupted = { interruptions.append($0) }
        let stopped = NSError(domain: SCStreamError.errorDomain, code: -3817)
        session.captureStopped(old, error: stopped)
        #expect(session.capturing && errors.isEmpty)
        session.captureStopped(source, error: NSError(domain: "Other", code: -3817))
        #expect(session.captureRestart != nil)
        session.captureStopped(source, error: stopped)
        session.captureStopped(source, error: stopped)
        session.screensWoke()
        #expect(!session.capturing && session.lastScreenFrameAt == nil && source.stopped)
        #expect(session.captureRestart == nil && !session.restartsCapture(source))
        #expect(interruptions == [.stopped])
        #expect(errors == [ErrorEvent(code: "capture_start", message: ScreenCapturer.sharingStopped)])
    }

    /// Stop and Escape pause input, not capture: a capture the system stops
    /// during the pause restarts, so the user resumes onto the current screen.
    @Test func aPauseDoesNotHoldBackARestart() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        var logs: [String] = []
        session.events.log = { logs.append($0) }

        session.captureStopped(c)
        session.userStop()  // a restart waits when the user pauses
        #expect(session.stopped && session.captureRestart != nil && session.restartsCapture(c))

        session.captureStartFailed(c, error: Self.gone, permitted: true)  // it ran, during the pause, and failed
        #expect(session.captureRestart != nil && session.captureRestarts == 2)
        #expect(logs.last == "capture: restart failed; restarting in 2 s")

        session.captureRestart?.cancel()
        session.captureRestart = nil
        session.captureStopped(c)  // the system stops capture again, still paused
        #expect(session.captureRestart != nil && session.captureRestarts == 3)
        session.close()
    }

    @Test func aClosedSessionOrAReplacedCaptureIsNotRestarted() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        session.capturer = session.newCapturer()
        #expect(!session.restartsCapture(c))

        session.capturer = c
        session.captureRestarts = 1
        session.close()
        #expect(!session.restartsCapture(c))
        session.scheduleCaptureRestart(of: c, why: "capture: the displays woke")
        session.screensWoke()
        #expect(session.captureRestart == nil && session.captureRestarts == 1)
    }

    /// A last picture of the stopped stream (a snapshot, or a frame already on
    /// its way) can arrive while the restart waits. Counting it as a recovery
    /// made the restart, when it failed, look like a first start: reported at
    /// once and never tried again.
    @Test func aLateFrameOfTheStoppedStreamIsNotARecovery() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        var errors: [String] = []
        session.events.error = { errors.append($0.code) }

        session.captureStopped(c)
        session.captureRecovered()
        #expect(session.captureRestarts == 1)

        session.cancelCaptureRestart()  // the restart ran, and failed
        session.captureStartFailed(c, error: Self.gone, permitted: true)
        #expect(session.captureRestart != nil && session.captureRestarts == 2 && errors.isEmpty)

        session.cancelCaptureRestart()  // the next one ran, and a frame came
        session.captureRecovered()
        #expect(session.captureRestarts == 0)
        session.close()
    }

    @Test func aRecoveredCaptureGetsAFreshDelayAndOneReportOnTheNextInterruption() {
        var config = SessionConfig()
        config.sharedDisplayID = 7
        config.inputTap = false
        let session = ClientSession(config: config)
        defer { session.close() }
        var logs: [String] = []
        var errors: [String] = []
        session.events.log = { logs.append($0) }
        session.events.error = { errors.append($0.code) }

        for outage in 1...2 {
            let c = session.newCapturer()
            session.capturer = c
            session.captureStopped(c)
            #expect(session.captureRestart != nil && session.captureRestarts == 1)
            #expect(logs.last == "capture: stopped by the system; restarting in 1 s")

            // Advance the scheduled attempts without starting a real stream.
            for attempt in 1...7 {
                session.cancelCaptureRestart()
                session.captureStartFailed(c, error: Self.gone, permitted: true)
                #expect(session.captureRestart != nil)
                #expect(errors.count == (attempt < 6 ? outage - 1 : outage))
            }
            session.cancelCaptureRestart()
            var frame = LinkedDisplayTests.frame(7)
            frame.seq = UInt32(outage)
            session.recordFrame(frame)
            #expect(session.lastFrameSeq == frame.seq)
            #expect(session.captureRestarts == 0)
        }
        #expect(errors == ["capture_start", "capture_start"])
    }

    @Test func aWakeDoesNotRetryAfterPermissionIsLost() {
        let session = ClientSession(config: SessionConfig())
        defer { session.close() }
        let c = session.newCapturer()
        session.capturer = c
        session.captureStopped(c)
        session.cancelCaptureRestart()
        var errors: [String] = []
        session.events.error = { errors.append($0.code) }

        session.captureStartFailed(c, error: Self.gone, permitted: false)
        session.screensWoke()
        #expect(session.captureRestart == nil && errors == ["capture_start"])
    }

    @Test func restartingKeepsTheScreenChosenByThePointerAtSessionStart() {
        var config = SessionConfig()
        config.captureMode = .screen
        config.sharedDisplayID = nil
        let session = ClientSession(config: config)
        defer { session.close() }
        let original = session.configCapture { 7 }
        #expect(original.displayID == 7)
        let source = ScreenCapturer(options: original, clock: session.clock) { _ in }
        session.capturer = source
        source.stop()  // The restart stops the source before creating its replacement.

        let afterWake = session.configCapture { 8 }
        #expect(afterWake.displayID == 7)
    }

    @Test func aLinkedDisplayNeverFallsBackToSingleDisplayRecovery() {
        var config = SessionConfig()
        config.sharedDisplayID = 7
        config.linkedDisplays = LinkedDisplayTests.selection
        let session = ClientSession(config: config)
        defer { session.close() }
        let c = session.newCapturer()
        session.capturer = c
        session.captureStopped(c)
        #expect(session.captureRestart == nil && session.captureRestarts == 0)
    }

    @Test func stoppingTheSourceDuringBackoffPreventsItsRestart() throws {
        var config = SessionConfig()
        config.sharedDisplayID = 7
        config.inputTap = false
        let session = ClientSession(config: config)
        defer { session.close() }
        let c = session.newCapturer()
        session.capturer = c
        c.onStop = { [weak session, weak c] _ in
            if let c { session?.captureStopped(c) }
        }

        c.streamStopped(Self.gone)
        try #require(session.captureRestart != nil && session.restartsCapture(c))
        c.stop()  // the bound process exited while the restart was waiting
        #expect(!session.restartsCapture(c))
    }

    @Test func ownStopIsNotRestarted() {
        let session = ClientSession(config: SessionConfig())
        let c = session.newCapturer()
        session.capturer = c
        var notifications = 0
        c.onStop = { _ in notifications += 1 }
        c.stop()
        c.streamStopped(Self.gone)
        #expect(notifications == 0)
        session.captureStopped(c)
        #expect(session.captureRestart == nil && session.captureRestarts == 0)
    }

    /// Closing a MacBook lid marks displays asleep (`Displays.inventory()` returns
    /// `nil` or marks the built-in display sleeping) before ScreenCaptureKit
    /// finishes stopping the stream. An in-flight frame landing in that window
    /// must be dropped without tearing down the session or forcing display review.
    @Test func inFlightFrameDuringLidCloseDoesNotEndSingleDisplaySharing() async throws {
        var config = SessionConfig()
        config.captureMode = .screen
        config.sharedDisplayID = 7
        config.inputTap = false
        let session = ClientSession(config: config)
        defer { session.close() }
        var topology: DisplayTopology? = nil
        session.inventory = { topology }
        var ended: [String] = []
        session.events.sharingEnded = { ended.append($0) }
        var sent = 0
        session.events.frame = { _ in sent += 1 }

        let c = session.newCapturer()
        session.capturer = c
        session.capturing = true
        let frame = LinkedDisplayTests.frame(7)

        // 1. All displays asleep / mid-reconfiguration (`inventory()` returns `nil`).
        c.onFrame(frame)
        await Task.yield()
        try await Task.sleep(for: .milliseconds(20))
        #expect(ended.isEmpty && !session.stopped && sent == 0)

        // 2. Clamshell lid close: built-in display 7 is sleeping while display 3 stays awake.
        topology = DisplayTopology([
            ScreenEndpoint(id: 3, rect: CGRect(x: -800, y: 0, width: 800, height: 500), scale: 1),
            ScreenEndpoint(id: 7, active: false, sleeping: true, rect: CGRect(x: 0, y: 0, width: 800, height: 500), scale: 1),
        ], main: 3)
        c.onFrame(frame)
        try await Task.sleep(for: .milliseconds(20))
        #expect(ended.isEmpty && !session.stopped && sent == 0)

        // 3. `screensAsleep == true` (e.g. stand-in display during lid transition).
        session.screensAsleep = true
        topology = DisplayTopology([
            ScreenEndpoint(id: 3, rect: CGRect(x: -800, y: 0, width: 800, height: 500), scale: 1),
        ], main: 3)
        c.onFrame(frame)
        try await Task.sleep(for: .milliseconds(20))
        #expect(ended.isEmpty && !session.stopped && sent == 0)

        // 4. Genuine awake display removal still ends sharing and requests review.
        session.screensAsleep = false
        c.onFrame(frame)
        for _ in 0..<20 where ended.isEmpty { try await Task.sleep(for: .milliseconds(10)) }
        #expect(ended == ["display_changed"] && session.stopped && sent == 0)
    }

    @Test func systemSleepAndWakeNotificationsDeferAndRestoreCaptureWithoutDuplicateRestarts() {
        let session = ClientSession(config: SessionConfig())
        defer { session.close() }
        let c = session.newCapturer()
        session.capturer = c
        session.capturing = true
        var logs: [String] = []
        session.events.log = { logs.append($0) }
        let center = NotificationCenter()
        session.watchScreens(center: center)

        // Sleep arrives first, then SCStream reports stop while asleep.
        center.post(name: NSWorkspace.willSleepNotification, object: nil)
        #expect(session.screensAsleep)
        session.captureStopped(c)
        #expect(session.captureRestart == nil && !session.capturing && session.captureRestarts == 1)

        // Paired system + display wake notifications schedule a single 1 s restart.
        center.post(name: NSWorkspace.didWakeNotification, object: nil)
        center.post(name: NSWorkspace.screensDidWakeNotification, object: nil)
        #expect(!session.screensAsleep && session.captureRestart != nil && session.captureRestarts == 2)
        #expect(logs.filter { $0.contains("the displays woke") }.count == 1)
    }

    @Test func sleepCancelsPendingSystemStopRestartUntilWake() {
        let session = ClientSession(config: SessionConfig())
        defer { session.close() }
        let c = session.newCapturer()
        session.capturer = c
        session.capturing = true
        let center = NotificationCenter()
        session.watchScreens(center: center)

        // Stream stops slightly before macOS delivers screensDidSleepNotification.
        session.captureStopped(c)
        #expect(session.captureRestart != nil && session.captureRestarts == 1)

        center.post(name: NSWorkspace.screensDidSleepNotification, object: nil)
        #expect(session.screensAsleep && session.captureRestart == nil && !session.capturing && session.captureRestarts == 1)

        center.post(name: NSWorkspace.screensDidWakeNotification, object: nil)
        #expect(!session.screensAsleep && session.captureRestart != nil && session.captureRestarts == 2)
    }

    @Test func screenLockWithoutDisplaySleepRecoversOnUnlock() {
        let session = ClientSession(config: SessionConfig())
        defer { session.close() }
        let c = session.newCapturer()
        session.capturer = c
        session.capturing = true
        let workspace = NotificationCenter()
        let distributed = NotificationCenter()
        session.watchScreens(center: workspace, distributedCenter: distributed)

        distributed.post(name: ClientSession.screenLockedNotification, object: nil)
        #expect(session.screenLocked && !session.displayAsleep && !session.sessionInactive && session.screensAsleep)
        session.captureStopped(c)
        #expect(session.captureRestart == nil && !session.capturing && session.captureRestarts == 1)

        distributed.post(name: ClientSession.screenUnlockedNotification, object: nil)
        #expect(!session.screenLocked && !session.screensAsleep)
        #expect(session.captureRestart != nil && session.captureRestarts == 2)
    }

    @Test func screenLockAndDisplaySleepDoNotResumeOnDisplayWakeAlone() {
        let session = ClientSession(config: SessionConfig())
        defer { session.close() }
        let c = session.newCapturer()
        session.capturer = c
        session.capturing = true
        let workspace = NotificationCenter()
        let distributed = NotificationCenter()
        session.watchScreens(center: workspace, distributedCenter: distributed)

        distributed.post(name: ClientSession.screenLockedNotification, object: nil)
        workspace.post(name: NSWorkspace.screensDidSleepNotification, object: nil)
        #expect(session.screenLocked && session.displayAsleep && session.screensAsleep)
        session.captureStopped(c)
        #expect(session.captureRestart == nil && !session.capturing && session.captureRestarts == 1)

        // Display wakes briefly while still locked: must NOT restart capture yet.
        workspace.post(name: NSWorkspace.screensDidWakeNotification, object: nil)
        #expect(!session.displayAsleep && session.screenLocked && session.screensAsleep)
        #expect(session.captureRestart == nil && session.captureRestarts == 1)

        // Unlocking clears the final gate and schedules capture recovery.
        distributed.post(name: ClientSession.screenUnlockedNotification, object: nil)
        #expect(!session.screenLocked && !session.screensAsleep)
        #expect(session.captureRestart != nil && session.captureRestarts == 2)
    }

    @Test func fastUserSwitchResignAndBecomeActiveRestoresCapture() {
        let session = ClientSession(config: SessionConfig())
        defer { session.close() }
        let c = session.newCapturer()
        session.capturer = c
        session.capturing = true
        let workspace = NotificationCenter()
        let distributed = NotificationCenter()
        session.watchScreens(center: workspace, distributedCenter: distributed)

        workspace.post(name: NSWorkspace.sessionDidResignActiveNotification, object: nil)
        #expect(session.sessionInactive && session.screensAsleep)
        session.captureStopped(c)
        #expect(session.captureRestart == nil && !session.capturing && session.captureRestarts == 1)

        // Display wake while another user session is active must not resume.
        workspace.post(name: NSWorkspace.screensDidWakeNotification, object: nil)
        #expect(session.screensAsleep && session.captureRestart == nil)

        workspace.post(name: NSWorkspace.sessionDidBecomeActiveNotification, object: nil)
        #expect(!session.sessionInactive && !session.screensAsleep)
        #expect(session.captureRestart != nil && session.captureRestarts == 2)
    }

    @Test func screenObserversDetachOnCloseAndDeinit() {
        let workspace = NotificationCenter()
        let distributed = NotificationCenter()

        let session = ClientSession(config: SessionConfig())
        session.watchScreens(center: workspace, distributedCenter: distributed)
        session.close()
        distributed.post(name: ClientSession.screenLockedNotification, object: nil)
        workspace.post(name: NSWorkspace.sessionDidResignActiveNotification, object: nil)
        #expect(!session.screensAsleep && !session.screenLocked && !session.sessionInactive)

        weak var weakSession: ClientSession?
        do {
            let ephemeral = ClientSession(config: SessionConfig())
            ephemeral.watchScreens(center: workspace, distributedCenter: distributed)
            weakSession = ephemeral
        }
        #expect(weakSession == nil)
        workspace.post(name: NSWorkspace.screensDidSleepNotification, object: nil)
        distributed.post(name: ClientSession.screenLockedNotification, object: nil)
        workspace.post(name: NSWorkspace.sessionDidBecomeActiveNotification, object: nil)
        distributed.post(name: ClientSession.screenUnlockedNotification, object: nil)
    }
}
