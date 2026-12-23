import Foundation
import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

/// A System Settings switch may still refer to an older copy. Only use
/// synthetic process grants and sessions. Never ask macOS for permission.
@MainActor @Suite struct ScreenPermissionLoopTests {
    @Test func deniedOnLaunchAndReconnectCannotStartAnotherCapture() {
        let state = onboardingState()
        state.onboarded = true
        state.readPermissions = { .init(screenRecording: false, accessibility: true, microphone: .allowed) }
        var starts = 0
        state.ensureBrain = { _, _ in starts += 1 }
        var opened: [SettingsView.Pane] = []
        state.showSettings = { opened.append($0) }
        state.connect()
        #expect(state.status == .off)
        #expect(state.problemSettingsPane == .privacy)
        state.retryArkAccess()
        #expect(opened == [.privacy])
        #expect(starts == 0)
        #expect(state.session == nil)
        #expect(state.permissionRepairs.isEmpty)
    }

    @Test func captureRefusalDespitePositivePreflightSurvivesQuitAndReopen() {
        let state = onboardingState()
        state.onboarded = true
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        let source = ClientSession(config: SessionConfig())
        state.session = source
        state.wire(source)
        state.status = .connected
        state.arkFrameReady = true
        state.pendingText = ["synthetic request"]
        var panes: [SettingsView.Pane] = []
        state.showSettings = { panes.append($0) }
        source.events.captureInterrupted(.permission)
        #expect(state.screenCaptureRefused && state.needsScreenPermissionHelp)
        #expect(state.session == nil && !state.arkFrameReady && state.pendingText.isEmpty)
        #expect(state.draft == "synthetic request")
        #expect(panes == [.privacy])
        source.events.captureInterrupted(.permission)
        #expect(panes == [.privacy])

        let reloaded = AppState(store: state.defaults, edition: .openSource)
        reloaded.readPermissions = state.readPermissions
        reloaded.keyIsSaved = { _ in false }
        reloaded.showSettings = { panes.append($0) }
        reloaded.recordReadiness = { _ in }
        var starts = 0
        reloaded.ensureBrain = { _, _ in starts += 1 }
        reloaded.connect()
        reloaded.retryArkAccess()
        #expect(starts == 0 && reloaded.session == nil)
        #expect(panes == [.privacy, .privacy])
        #expect(reloaded.checkReadiness(for: .typed)?.id == "screen-recording")
        #expect(reloaded.canReconnectCapture(reloaded.currentPermissions()))
        reloaded.reconnectAfterPermissionCheck()
        #expect(starts == 1)
        #expect(!reloaded.screenCaptureRefused)
        #expect(reloaded.pendingText.isEmpty && reloaded.answer == nil)
        reloaded.reconnectAfterPermissionCheck()
        #expect(starts == 1)
    }

    @Test func onlyFirstRunOffersAPromptAndAnExistingSwitchIsNeverResetByNavigation() {
        let state = onboardingState()
        var prompts: [Bool] = []
        func visit(_ setup: Bool) {
            state.openScreenRecordingSettings(fromSetup: setup) { request, _ in prompts.append(request) }
        }
        visit(true)
        state.permissionRepairs[.screenRecording] = .manual
        visit(true)
        state.permissionRepairs.removeAll()
        state.onboarded = true
        visit(false)
        visit(true)
        #expect(prompts == [true, false, false, false])
        #expect(state.permissionRepairs.isEmpty && !state.resettingPermission)
    }

    @Test func permissionChangeWhileSettingsAreOpenRequiresDeliberateReconnect() {
        let state = onboardingState()
        state.onboarded = true
        state.readPermissions = { .init(screenRecording: false, accessibility: true, microphone: .allowed) }
        var starts = 0
        state.ensureBrain = { _, _ in starts += 1 }
        state.connect()
        let poll = PermissionsModel()
        poll.poll(state)
        defer { poll.stopPolling() }
        state.reconnectAfterPermissionCheck()
        #expect(starts == 0)
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        poll.refresh()
        #expect(starts == 0 && !state.screenCaptureRefused)
        state.reconnectAfterPermissionCheck()
        #expect(starts == 1 && !state.needsScreenPermissionHelp)
    }

    @Test func oldSessionsAndUserStopsCannotPoisonFuturePermissionChecks() {
        let state = onboardingState()
        state.onboarded = true
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        let stale = ClientSession(config: SessionConfig())
        state.wire(stale)
        let active = ClientSession(config: SessionConfig())
        state.session = active
        state.wire(active)
        state.status = .connected
        var settings = 0
        state.showSettings = { _ in settings += 1 }
        stale.events.captureInterrupted(.permission)
        active.events.error(ErrorEvent(code: "capture_start", message: ScreenCapturer.needsScreenRecording))
        #expect(!state.screenCaptureRefused && state.session === active)
        active.events.captureInterrupted(.stopped)
        #expect(!state.needsScreenPermissionHelp && !state.screenCaptureRefused)
        #expect(state.session == nil && settings == 0 && state.answer == AppState.screenStoppedMessage)
        var starts = 0
        state.ensureBrain = { _, _ in starts += 1 }
        state.retryArkAccess()
        #expect(starts == 1 && state.answer == nil)
    }

    @Test func linkedDenialRequiresBothPermissionAndScopeReview() {
        let state = onboardingState()
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        let session = ClientSession(config: SessionConfig())
        state.session = session
        state.status = .connected
        state.wire(session)
        session.events.sharingEnded("screen_recording")
        #expect(state.needsScreenPermissionHelp && state.screenCaptureRefused)
        #expect(state.reviewDisplays && state.linkedDisplays == nil)
        #expect(!state.canReconnectCapture(state.currentPermissions()))
    }
}
