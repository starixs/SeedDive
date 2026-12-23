import AppKit
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor
@Suite struct PermissionGuideAppTests {
    @Test func slimFloatingBarRendersDragNextAndDoneStatesInLightAndDark() {
        _ = NSApplication.shared
        let appURL = URL(fileURLWithPath: "/Applications/StarDive.app")

        let drag = PermissionGuideState(
            focus: .accessibility,
            grants: .init(screenRecording: false, accessibility: false, microphone: .notAsked)
        )
        var next = drag
        next.update(grants: .init(screenRecording: false, accessibility: true, microphone: .notAsked))

        var done = PermissionGuideState(
            focus: .screenRecording,
            grants: .init(screenRecording: false, accessibility: true, microphone: .allowed)
        )
        done.update(grants: .init(screenRecording: true, accessibility: true, microphone: .allowed))

        for scheme in [ColorScheme.light, .dark] {
            for guide in [drag, next, done] {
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

    @Test func completingOnboardingDismissesTheFloatingBar() {
        let state = onboardingState()
        state.keyIsSaved = { _ in true }
        var dismissed = 0
        state.dismissPermissionGuide = { dismissed += 1 }

        var finished = 0
        let view = OnboardingView(state: state, flow: .walked(to: .share), previewGrants: [true, true, true]) {
            finished += 1
        }
        view.complete()
        #expect(dismissed == 1)
        #expect(finished == 1)
    }
}
