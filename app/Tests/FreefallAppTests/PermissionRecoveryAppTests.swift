import AppKit
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor
@Suite struct PermissionRecoveryAppTests {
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
        let resetLabel = tr("重置\(ControlPermission.displayName())旧权限", "Reset stale \(ControlPermission.displayName()) permission")
        let revealLabel = tr("在访达中显示 SeedDive", "Reveal SeedDive in Finder")
        #expect(entries.contains { $0.control && $0.label == resetLabel && !($0.hint ?? "").isEmpty })
        #expect(entries.contains { $0.control && $0.label == revealLabel && !($0.hint ?? "").isEmpty })
        for e in entries where e.control {
            #expect(!(e.hint ?? "").isEmpty, "Control \"\(e.label)\" missing VoiceOver hint")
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
}
