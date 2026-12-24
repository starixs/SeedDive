import AppKit
import FreefallClient
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor
@Suite struct PermissionRecoveryAppTests {
    @Test func upgradedInstallWithBothGrantsMissingOffersCleanTriggerAndRepairSheetControls() {
        _ = NSApplication.shared
        let state = onboardingState()
        state.readPermissions = { .init(screenRecording: false, accessibility: false, microphone: .denied) }
        OBAccessibilityLog.entries = []
        OBAccessibilityLog.recording = true
        defer { OBAccessibilityLog.recording = false }
        state.settingsPane = .privacy
        let settings = SettingsView(state: state).environment(\.onboardingStatic, true)
        #expect(ImageRenderer(content: settings).cgImage != nil)
        let primaryLabels = OBAccessibilityLog.entries.filter(\.control).map(\.label)
        #expect(primaryLabels.contains(tr("排查与修复系统权限", "Troubleshoot and repair permissions")))

        // The troubleshooting sheet exposes independent resets, Finder reveal and restart.
        OBAccessibilityLog.entries = []
        let sheet = PermissionRepairSheet(state: state, missing: [.accessibility, .screenRecording])
            .environment(\.onboardingStatic, true)
        #expect(ImageRenderer(content: sheet).cgImage != nil)
        let sheetLabels = OBAccessibilityLog.entries.filter(\.control).map(\.label)
        for kind in [PermissionKind.accessibility, .screenRecording] {
            let name = kind.displayName()
            #expect(sheetLabels.contains(tr("重置\(name)旧权限", "Reset stale \(name) permission")))
        }
        #expect(sheetLabels.contains(tr("重启 StarDive 并检查权限", "Restart StarDive and check permissions")))
        #expect(sheetLabels.contains(tr("在访达中显示 StarDive", "Reveal StarDive in Finder")))
    }

    @Test func resetReopensOnlyTheRequestedServiceAndDoesNotRepeatWhileWaitingForMacOS() throws {
        let state = onboardingState()
        state.readPermissions = { .init(screenRecording: false, accessibility: false, microphone: .denied) }
        var resets: [PermissionKind] = []
        var panes: [PermissionKind] = []
        var complete: (@MainActor (PermissionRecovery.ResetOutcome) -> Void)?
        func click(_ kind: PermissionKind) {
            state.repairPermission(kind, reset: { service, callback in
                resets.append(service)
                complete = callback
            }, reopen: { service, _ in panes.append(service) })
        }

        click(.screenRecording)
        click(.accessibility)
        click(.screenRecording)
        #expect(resets == [.screenRecording])
        #expect(panes.isEmpty)
        let finishScreen = try #require(complete)
        finishScreen(.succeeded(usedAdminPrompt: false))
        complete = nil
        #expect(state.permissionRepairs[.screenRecording] == .awaitingGrant)
        #expect(!state.currentPermissions().screenRecordingWorks)
        click(.screenRecording)
        click(.accessibility)
        let finishControl = try #require(complete)
        finishControl(.succeeded(usedAdminPrompt: true))
        click(.screenRecording)
        #expect(resets == [.screenRecording, .accessibility])
        #expect(panes == resets)

        // The second service becomes effective immediately. The first still
        // looks off in the freshly launched copy and needs manual replacement.
        let permissions = PermissionsModel()
        permissions.poll(state)
        state.readPermissions = { .init(screenRecording: false, accessibility: true, microphone: .allowed) }
        permissions.refresh()
        permissions.stopPolling()
        #expect(state.permissionRepairs == [.screenRecording: .awaitingGrant])
        let relaunched = AppState(store: state.defaults)
        relaunched.readPermissions = { .init(screenRecording: false, accessibility: true, microphone: .allowed) }
        #expect(relaunched.resumePermissionRepairs())
        #expect(relaunched.permissionRepairs == [.screenRecording: .manual])
        #expect(!relaunched.resumePermissionRepairs())
        relaunched.repairPermission(.screenRecording, reset: { _, _ in Issue.record("Repeated a completed reset") })
    }

    @Test func repairRechecksLiveGrantsAndSkipsMicrophoneAndRecentFrames() {
        let state = onboardingState()
        state.readPermissions = { .init(screenRecording: false, accessibility: true, microphone: .denied) }
        state.session = ClientSession(config: SessionConfig())
        state.session?.noteScreenFrame()
        for kind in PermissionKind.allCases {
            state.repairPermission(kind, reset: { _, _ in Issue.record("Unexpected reset for \(kind)") })
        }
        #expect(state.permissionRepairs.isEmpty)
        #expect(!state.resumePermissionRepairs())
    }

    @Test func aFrameCannotFinishARepairButSystemApprovalClearsItAndTheRestartMarker() {
        let state = onboardingState()
        state.readPermissions = { .init(screenRecording: false, accessibility: true, microphone: .allowed) }
        state.repairPermission(.screenRecording, reset: { _, finish in finish(.succeeded(usedAdminPrompt: false)) },
                               reopen: { _, _ in })
        state.session = ClientSession(config: SessionConfig())
        state.session?.noteScreenFrame()
        let permissions = PermissionsModel()
        permissions.poll(state)
        defer { permissions.stopPolling() }
        #expect(permissions.grants?.screenFramesSeen == true)
        #expect(state.permissionRepairs[.screenRecording]?.status == tr("待核实", "Unconfirmed"))
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        permissions.refresh()
        #expect(state.permissionRepairs.isEmpty)
        #expect(!state.resumePermissionRepairs())
    }

    @Test func cancelledOrFailedResetDoesNotPromptOrScheduleARestart() {
        let state = onboardingState()
        state.readPermissions = { .init(screenRecording: true, accessibility: false, microphone: .allowed) }
        for outcome in [PermissionRecovery.ResetOutcome.cancelled, .failed("test failure")] {
            state.repairPermission(.accessibility, reset: { _, callback in callback(outcome) },
                                   reopen: { _, _ in Issue.record("Unexpected permission prompt") })
            #expect(!state.resettingPermission)
            #expect(state.permissionRepairs[.accessibility] == (outcome == .cancelled ? .cancelled : .failed))
            #expect(!state.resumePermissionRepairs())
        }
    }

    @Test func restartingWithoutResetChecksActualPermissionsOnce() {
        let state = onboardingState()
        state.rememberPermissionRepairs(restarting: true)
        let relaunched = AppState(store: state.defaults)
        relaunched.readPermissions = { .init(screenRecording: true, accessibility: false, microphone: .denied) }
        #expect(relaunched.resumePermissionRepairs())
        #expect(relaunched.permissionRepairs == [.accessibility: .checked])
        #expect(!relaunched.resumePermissionRepairs())
    }

    @Test func captureRecoveryNeedsBothGrantsAndAnIdleSessionWithoutFrames() {
        let state = onboardingState()
        state.status = .connected
        var grants = InputReadiness.Permissions(screenRecording: true, accessibility: true, microphone: .denied)
        #expect(!state.canReconnectCapture(grants))
        state.arkCaptureIssue = "Check Screen Recording permission"
        #expect(state.canReconnectCapture(grants))
        grants.accessibility = false
        #expect(!state.canReconnectCapture(grants))
        grants.accessibility = true
        grants.screenFramesSeen = true
        #expect(!state.canReconnectCapture(grants))
        grants.screenFramesSeen = false
        state.pendingText = ["sample"]
        #expect(!state.canReconnectCapture(grants))
    }

    @Test func failedResetStillNeedsManualRepairAfterAnotherServiceIsGranted() {
        let state = onboardingState()
        state.readPermissions = { .init(screenRecording: false, accessibility: false, microphone: .denied) }
        state.repairPermission(.screenRecording, reset: { _, callback in callback(.failed("test failure")) })
        state.rememberPermissionRepairs(restarting: true)
        let next = AppState(store: state.defaults)
        next.readPermissions = state.readPermissions
        #expect(next.resumePermissionRepairs())
        #expect(next.permissionRepairs[.screenRecording] == .manual)
        next.repairPermission(.accessibility, reset: { _, callback in callback(.succeeded(usedAdminPrompt: false)) },
                              reopen: { _, _ in })
        next.readPermissions = { .init(screenRecording: false, accessibility: true, microphone: .allowed) }
        let permissions = PermissionsModel()
        permissions.poll(next)
        permissions.stopPolling()
        let last = AppState(store: state.defaults)
        last.readPermissions = { .init(screenRecording: false, accessibility: true, microphone: .allowed) }
        #expect(last.resumePermissionRepairs())
        #expect(last.permissionRepairs == [.screenRecording: .manual])
    }

    @Test func onboardingShowsRecoveryControlsAfterOpeningSettingsWithFullVoiceOverMetadata() async {
        let state = onboardingState()
        _ = NSApplication.shared
        OBAccessibilityLog.entries = []
        OBAccessibilityLog.recording = true
        defer { OBAccessibilityLog.recording = false }

        var install = SpeechInstall()
        for m in LocalSpeechModel.all { install.status(line: "\(m.id) missing") }

        let view = OnboardingView(
            state: state,
            flow: .walked(to: .share),
            previewGrants: [false, true, true],
            speechPreview: install,
            openedPanes: ["Privacy_Accessibility"]
        ).environment(\.onboardingStatic, true)

        let renderer = ImageRenderer(content: view)
        renderer.scale = 0.25
        #expect(renderer.cgImage != nil)

        let entries = OBAccessibilityLog.entries
        let repairTrigger = tr("排查与修复系统权限", "Troubleshoot and repair permissions")
        #expect(entries.contains { $0.control && $0.label == repairTrigger && !($0.hint ?? "").isEmpty })
        for e in entries where e.control {
            #expect(!(e.hint ?? "").isEmpty, "Control \"\(e.label)\" missing VoiceOver hint")
        }

        // Verify the sub-sheet itself keeps full VoiceOver metadata for every repair action.
        OBAccessibilityLog.entries = []
        let sheet = PermissionRepairSheet(state: state, missing: [.accessibility])
            .environment(\.onboardingStatic, true)
        let sheetRenderer = ImageRenderer(content: sheet)
        sheetRenderer.scale = 0.25
        #expect(sheetRenderer.cgImage != nil)
        let sheetEntries = OBAccessibilityLog.entries
        let resetLabel = tr("重置\(ControlPermission.displayName())旧权限", "Reset stale \(ControlPermission.displayName()) permission")
        let revealLabel = tr("在访达中显示 StarDive", "Reveal StarDive in Finder")
        #expect(sheetEntries.contains { $0.control && $0.label == resetLabel && !($0.hint ?? "").isEmpty })
        #expect(sheetEntries.contains { $0.control && $0.label == revealLabel && !($0.hint ?? "").isEmpty })
        for e in sheetEntries where e.control {
            #expect(!(e.hint ?? "").isEmpty, "Sheet control \"\(e.label)\" missing VoiceOver hint")
        }
    }

    @Test func accessibilityProblemDescriptionNamesActiveSystemPermission() {
        let state = onboardingState()
        state.readPermissions = {
            .init(screenRecording: true, accessibility: false, microphone: .allowed)
        }
        state.ask("scroll down")
        #expect(state.answerIsProblem)
        let desc = state.problemDescription ?? ""
        #expect(desc.contains(ControlPermission.displayName()))
    }

    @Test func repairScreenRecordingWorksWhenPreflightIsStaleRefusedAndClearsLatch() {
        let state = onboardingState()
        state.onboarded = true
        state.defaults.set(true, forKey: PermissionRepair.refusedKey)
        var screenPreflight = true
        state.readPermissions = {
            .init(screenRecording: screenPreflight, accessibility: true, microphone: .allowed)
        }
        var resetCalled = 0
        var reopened: [PermissionKind] = []
        state.repairPermission(
            .screenRecording,
            reset: { kind, callback in
                #expect(kind == .screenRecording)
                resetCalled += 1
                // Simulate tccutil wiping the stale entry so preflight drops to false.
                screenPreflight = false
                callback(.succeeded(usedAdminPrompt: true))
            },
            reopen: { kind, _ in reopened.append(kind) }
        )

        #expect(resetCalled == 1)
        #expect(reopened == [.screenRecording])
        #expect(!state.screenCaptureRefused)
        #expect(state.permissionRepairs[.screenRecording] == .awaitingGrant)

        // Relaunching after macOS "Quit & Reopen" resumes on Settings > Privacy.
        let relaunched = AppState(store: state.defaults)
        let resumed = relaunched.consumePermissionFlowResume()
        #expect(resumed?.surface == .settings)
        #expect(resumed?.pendingKind == .screenRecording)
    }

    @Test func clearingStalePreflightViaSystemSettingsClearsScreenCaptureRefusedLatch() {
        let state = onboardingState()
        state.defaults.set(true, forKey: PermissionRepair.refusedKey)
        var preflight = true
        state.readPermissions = {
            .init(screenRecording: preflight, accessibility: true, microphone: .allowed)
        }

        let permissions = PermissionsModel()
        permissions.poll(state)
        defer { permissions.stopPolling() }
        // While stale preflight stays true, the refusal latch remains in place.
        #expect(state.screenCaptureRefused)

        // Once the user removes the old entry with − so preflight drops to false, the latch clears.
        preflight = false
        permissions.refresh()
        #expect(!state.screenCaptureRefused)

        // A subsequent fresh grant is immediately recognized.
        preflight = true
        permissions.refresh()
        #expect(!state.screenCaptureRefused)
        #expect(permissions.grants?.screenRecording == true)
    }

    @Test func onboardingAfterFailedRelaunchSurfacesStaleBannerAndDirectResetWithVoiceOver() {
        _ = NSApplication.shared
        let state = onboardingState()
        state.readPermissions = { .init(screenRecording: false, accessibility: true, microphone: .allowed) }
        state.resumedPermissionFlow = PermissionFlowResume(surface: .onboarding, pendingKind: .screenRecording, savedAt: 1000)

        OBAccessibilityLog.entries = []
        OBAccessibilityLog.recording = true
        defer { OBAccessibilityLog.recording = false }

        // Even with empty openedPanes (as happens right after macOS "Quit & Reopen"),
        // Onboarding surfaces both the stale-relaunch banner with one-click reset and troubleshooting.
        let view = OnboardingView(
            state: state,
            flow: .walked(to: .share),
            previewGrants: [true, false, true],
            openedPanes: []
        ).environment(\.onboardingStatic, true)

        let renderer = ImageRenderer(content: view)
        renderer.scale = 0.25
        #expect(renderer.cgImage != nil)

        let entries = OBAccessibilityLog.entries
        let screenName = PermissionKind.screenRecording.displayName()
        let directReset = tr("一键重置\(screenName)旧权限", "Reset stale \(screenName) permission")
        let repairTrigger = tr("排查与修复系统权限", "Troubleshoot and repair permissions")
        #expect(entries.contains { $0.control && $0.label == directReset && !($0.hint ?? "").isEmpty })
        #expect(entries.contains { $0.control && $0.label == repairTrigger && !($0.hint ?? "").isEmpty })
        for e in entries where e.control {
            #expect(!(e.hint ?? "").isEmpty, "Control \"\(e.label)\" missing VoiceOver hint")
        }
    }
}
