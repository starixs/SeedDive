import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallClient
import FreefallCore

private final class SilentMic: MicrophoneStreaming {
    var deviceID: UInt32?
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var hasInputDevice = true
    var starts = 0
    func start() throws { starts += 1 }
    func stop() {}
}

@MainActor
struct PushToTalkRetirementTests {
    @Test func officialAndQwenMultiStepRetirePushToTalkShortcut() {
        let suite = "PushToTalkRetirementTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let official = AppState(store: store, edition: .official)
        #expect(!official.usesPushToTalkShortcut)

        let open = AppState(store: store, edition: .openSource)
        open.provider = "Local"
        open.liveProvider = LiveProviders.appDefault
        #expect(open.usesPushToTalkShortcut)

        open.provider = Bailian.name
        open.liveProvider = LiveProviders.qwenDirect
        #expect(!open.usesPushToTalkShortcut)
    }

    @Test func retiredTalkShortcutNeverBlocksOpenShortcutValidation() {
        let conflictWhenActive = CommandBox.openShortcutProblem(
            open: .defaultTalk, talk: .defaultTalk, stop: nil, systemHeld: false
        )
        #expect(conflictWhenActive != nil)

        let clearWhenRetired = CommandBox.openShortcutProblem(
            open: .defaultTalk, talk: nil, stop: nil, systemHeld: false
        )
        #expect(clearWhenRetired == nil)
    }

    @Test func officialEditionNeverStartsLegacyPushToTalkRecording() {
        let suite = "PushToTalkRetirementTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = SilentMic()
        let state = AppState(store: store, mic: mic, edition: .official)
        state.onboarded = true
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        state.recordReadiness = { _ in }
        let island = IslandSession(state: state)
        island.send(.beginSpeech)
        #expect(!state.listening)
        #expect(mic.starts == 0)

        state.startListening()
        #expect(!state.listening)
        #expect(mic.starts == 0)
    }

    @Test func officialOnboardingAndCopyRetirePushToTalkAndStopListeningWording() {
        let suite = "PushToTalkRetirementTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store, edition: .official)
        state.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "u@example.com", displayName: "User", credits: 100,
            realtimeAvailable: true, skydiveAvailable: true
        ))
        let view = OnboardingView(state: state, flow: .walked(to: .share), previewGrants: [true, true, true])
        #expect(!view.showPointingExample)
        #expect(!view.talkHint.contains("按住"))
        #expect(!view.talkHint.contains("Hold"))

        #expect(!state.liveAudioNote.contains("停止监听"))
        #expect(!state.liveAudioNote.contains("Stop Listening"))
        #expect(state.liveAudioNote.contains(tr("暂停聆听", "Pause listening")))

        let settings = SettingsView(state: state)
        #expect(!settings.liveStreamNote.contains("停止监听"))
        #expect(!settings.liveStreamNote.contains("Stop Listening"))
        #expect(!AppState.testReplyText.contains("按住说话"))
        #expect(!AppState.testReplyText.contains("Hold the talk keys"))
    }
}
