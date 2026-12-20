@testable import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

@Test func SettingsNavigationKeepsLegacyDestinationsInFourSections() {
    typealias Pane = SettingsView.Pane
    #expect(Pane.sections == [.general, .models, .privacy, .about])
    #expect(Pane.allCases.allSatisfy { Pane.sections.contains($0.section) })
    #expect(Pane.shortcuts.section == .general)
    #expect(Pane.voice.section == .models)
    #expect(Pane.safety.section == .privacy)
    #expect(Pane.sections.allSatisfy { $0.section == $0 })
    #expect(Pane.sections.flatMap(\.destinations).map(\.rawValue) ==
            ["General", "Shortcuts", "Models", "Voice", "Privacy", "Safety", "About"])
    for pane in Pane.allCases {
        #expect(pane.destinations == pane.section.destinations)
    }
}

@MainActor
@Test func SettingsNavigationShowsOnlyTheSelectedSharingScope() {
    let state = onboardingState()
    state.captureMode = .app
    state.privateApp = "  "
    #expect(state.sharingScope == tr("请选择要共享的应用", "Choose an app to share"))
    state.privateApp = "Notes"
    #expect(state.sharingScope == tr("仅共享「Notes」", "Share only Notes"))
    state.captureMode = .screen
    #expect(state.sharingScope == tr("整个屏幕", "Entire screen"))
}

@MainActor
@Test func noSpeechHeardLocalizesAndOpensVoiceSettings() throws {
    let state = onboardingState()

    state.speechModel = "whisper:small"
    state.voiceLanguage = ""
    let zhNotice = try #require(state.voiceErrorNotice(for: ErrorEvent(code: "audio", message: "No speech heard"), chineseUI: true))
    #expect(zhNotice.short == "未识别到语音")
    #expect(zhNotice.full.contains("未识别到语音"))
    #expect(!zhNotice.full.contains("欧洲语言"))

    let enNotice = try #require(state.voiceErrorNotice(for: ErrorEvent(code: "audio", message: "No speech heard"), chineseUI: false))
    #expect(enNotice.short == "No speech heard")
    #expect(enNotice.full.contains("Settings > Voice"))

    state.speechModel = "parakeet:v3"
    let mismatchZh = try #require(state.voiceErrorNotice(for: ErrorEvent(code: "audio", message: "No speech heard"), chineseUI: true))
    #expect(mismatchZh.full.contains("Parakeet v3") && mismatchZh.full.contains("欧洲语言"))

    // Receiving the brain's "No speech heard" error routes Settings to Voice and updates overlay + card.
    let session = ClientSession(config: SessionConfig())
    state.session = session
    state.wire(session)
    session.handle(try Envelope(type: EventType.error, ts: 0,
                                data: JSONValue.from(ErrorEvent(code: "audio", message: "No speech heard"))))
    #expect(state.answerIsProblem)
    #expect(state.problemSettingsPane == .voice)
    #expect(state.overlay.model.labelText == tr("未识别到语音", "No speech heard"))

    // Non-voice task error routes back to General; privacy/capture issues route to Privacy.
    session.handle(try Envelope(type: EventType.error, ts: 0,
                                data: JSONValue.from(ErrorEvent(code: "task", message: "HTTP 429 rate limit"))))
    #expect(state.problemSettingsPane == .general)
    state.arkCaptureIssue = "screen recording denied"
    #expect(state.problemSettingsPane == .privacy)
}
