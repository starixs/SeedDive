import AppKit
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor
@Suite struct PermissionGuideAppTests {
    @Test func slimFloatingBarRendersAllClosedLoopStatesInLightAndDark() {
        _ = NSApplication.shared
        let appURL = URL(fileURLWithPath: "/Applications/StarDive.app")

        let drag = PermissionGuideState(
            focus: .accessibility,
            grants: .init(screenRecording: false, accessibility: false, microphone: .notAsked)
        )
        var postDropScreen = PermissionGuideState(
            focus: .screenRecording,
            grants: .init(screenRecording: false, accessibility: true, microphone: .notAsked)
        )
        postDropScreen.noteDropCompleted()

        var postDropAX = drag
        postDropAX.noteDropCompleted()

        var nextScreen = drag
        nextScreen.update(grants: .init(screenRecording: false, accessibility: true, microphone: .notAsked))

        var nextMic = PermissionGuideState(
            focus: .screenRecording,
            grants: .init(screenRecording: false, accessibility: true, microphone: .notAsked)
        )
        nextMic.update(grants: .init(screenRecording: true, accessibility: true, microphone: .notAsked))

        var done = PermissionGuideState(
            focus: .screenRecording,
            grants: .init(screenRecording: false, accessibility: true, microphone: .allowed)
        )
        done.update(grants: .init(screenRecording: true, accessibility: true, microphone: .allowed))

        for scheme in [ColorScheme.light, .dark] {
            for guide in [drag, postDropScreen, postDropAX, nextScreen, nextMic, done] {
                let vm = PermissionGuideViewModel(guide: guide, dragBundleURL: appURL)
                let view = PermissionGuideView(model: vm)
                    .environment(\.onboardingStatic, true)
                    .environment(\.colorScheme, scheme)
                let renderer = ImageRenderer(content: view)
                renderer.scale = 2
                #expect(renderer.cgImage != nil, "Failed to render slim bar in \(scheme)")
            }
        }
    }

    @Test func permissionFlowResumeSurvivesRelaunchAndConsumesOnce() {
        let state = onboardingState()
        state.onboarded = true
        state.rememberPermissionFlowResume(surface: .settings, kind: .screenRecording, now: 5000)

        let relaunched = AppState(store: state.defaults, edition: .openSource)
        relaunched.readPermissions = { .init(screenRecording: true, accessibility: false, microphone: .notAsked) }
        relaunched.keyIsSaved = { _ in false }
        relaunched.recordReadiness = { _ in }

        let resumed = relaunched.consumePermissionFlowResume(now: 5020)
        #expect(resumed == PermissionFlowResume(surface: .settings, pendingKind: .screenRecording, savedAt: 5000))
        #expect(relaunched.resumedPermissionFlow == resumed)
        #expect(resumed?.nextMissing(in: relaunched.currentPermissions()) == .accessibility)

        // One-shot: a subsequent launch must not reopen settings again.
        let secondLaunch = AppState(store: state.defaults, edition: .openSource)
        #expect(secondLaunch.consumePermissionFlowResume(now: 5025) == nil)
    }

    @Test func permissionsModelSyncsImmediatelyOnChangeNotificationIncludingMicrophone() {
        let state = onboardingState()
        var current = InputReadiness.Permissions(screenRecording: false, accessibility: false, microphone: .notAsked)
        state.readPermissions = { current }

        let model = PermissionsModel()
        model.poll(state)
        defer { model.stopPolling() }
        #expect(model.grants == current)

        current = InputReadiness.Permissions(screenRecording: false, accessibility: true, microphone: .allowed)
        NotificationCenter.default.post(name: PermissionsModel.didChangeNotification, object: nil)
        RunLoop.main.run(until: Date().addingTimeInterval(0.05))
        #expect(model.grants?.accessibility == true)
        #expect(model.grants?.microphone == .allowed)
    }

    @Test func onboardingLiveMicrophoneGrantReadsPolledPermissions() {
        let state = onboardingState()
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        let view = OnboardingView(state: state, flow: .walked(to: .share))
        #expect(view.axGranted)
        #expect(view.screenGranted)
        #expect(view.micGranted)
        #expect(view.grantedCount == 3)
    }

    @Test func completingOnboardingDismissesTheFloatingBarAndClearsResume() {
        let state = onboardingState()
        state.keyIsSaved = { _ in true }
        state.rememberPermissionFlowResume(surface: .onboarding, kind: .screenRecording, now: 1000)
        var dismissed = 0
        state.dismissPermissionGuide = { dismissed += 1 }

        var finished = 0
        let view = OnboardingView(state: state, flow: .walked(to: .share), previewGrants: [true, true, true]) {
            finished += 1
        }
        view.complete()
        #expect(dismissed == 1)
        #expect(finished == 1)
        #expect(state.consumePermissionFlowResume(now: 1010) == nil)
    }
}
