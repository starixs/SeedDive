import AppKit
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor
@Suite struct PermissionGuideAppTests {
    @Test func floatingGuideRendersAllStatesInLightAndDark() {
        _ = NSApplication.shared
        let appURL = URL(fileURLWithPath: "/Applications/StarDive.app")

        var advanced = PermissionGuideState(
            focus: .accessibility,
            grants: .init(screenRecording: false, accessibility: false, microphone: .notAsked)
        )
        advanced.update(grants: .init(screenRecording: false, accessibility: true, microphone: .notAsked))

        let states: [PermissionGuideState] = [
            PermissionGuideState(focus: .accessibility, grants: .init(screenRecording: false, accessibility: false, microphone: .notAsked)),
            advanced,
            PermissionGuideState(focus: .microphone, grants: .init(screenRecording: true, accessibility: true, microphone: .notAsked)),
            PermissionGuideState(focus: .microphone, grants: .init(screenRecording: true, accessibility: true, microphone: .allowed)),
        ]

        for scheme in [ColorScheme.light, .dark] {
            for guide in states {
                let vm = PermissionGuideViewModel(guide: guide, dragBundleURL: appURL)
                let view = PermissionGuideView(model: vm)
                    .environment(\.onboardingStatic, true)
                    .environment(\.colorScheme, scheme)
                let renderer = ImageRenderer(content: view)
                renderer.scale = 1
                #expect(renderer.cgImage != nil, "Failed to render guide for \(guide.active) in \(scheme)")
            }
        }
    }

    @Test func onboardingShowsFloatingGuideCalloutOnlyWhilePermissionsAreMissing() async {
        _ = NSApplication.shared
        let state = onboardingState()
        state.keyIsSaved = { _ in true }

        func renderLabels(grants: [Bool]) -> [OBAccessibilityLog.Entry] {
            OBAccessibilityLog.entries = []
            OBAccessibilityLog.recording = true
            defer { OBAccessibilityLog.recording = false }
            let view = OnboardingView(state: state, flow: .walked(to: .share), previewGrants: grants)
                .environment(\.onboardingStatic, true)
            let renderer = ImageRenderer(content: view)
            renderer.scale = 0.25
            #expect(renderer.cgImage != nil)
            return OBAccessibilityLog.entries
        }

        let missing = renderLabels(grants: [false, false, false])
        let guideLabel = tr("打开权限悬浮引导", "Show floating permission guide")
        #expect(missing.contains { $0.control && $0.label == guideLabel && !($0.hint ?? "").isEmpty })

        let allGranted = renderLabels(grants: [true, true, true])
        #expect(!allGranted.contains { $0.label == guideLabel })
    }

    @Test func completingOnboardingDismissesTheFloatingPermissionGuide() {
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

    @Test func settingsPrivacyPaneRendersFloatingGuideBannerWhenMissingPermissions() {
        _ = NSApplication.shared
        let state = onboardingState()
        state.readPermissions = { .init(screenRecording: false, accessibility: false, microphone: .notAsked) }
        state.settingsPane = .privacy
        let view = SettingsView(state: state).environment(\.onboardingStatic, true)
        let renderer = ImageRenderer(content: view)
        renderer.scale = 0.5
        #expect(renderer.cgImage != nil)
    }
}
