import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallClient
@testable import FreefallCore

@Suite("AppState Convergence and Abnormal-State Hardening")
struct ConvergenceAppTests {
    private struct EmptyMics: AudioInputListing {
        func inputDevices() -> [AudioInputDevice] { [] }
        func defaultInputDeviceID() -> UInt32? { nil }
    }

    @MainActor @Test("SettingsView.voiceBusy reflects drainingLiveTask during muted task execution")
    func voiceBusyReflectsDrainingLiveTask() throws {
        let suite = "ConvergenceVoiceBusy.\(UUID().uuidString)"
        let store = try #require(UserDefaults(suiteName: suite))
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store, microphones: EmptyMics())
        var cfg = SessionConfig()
        cfg.captureEnabled = false
        cfg.inputTap = false
        let client = ClientSession(config: cfg)
        client.opened()
        client.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: ["session": "s1"]))
        state.session = client
        state.wire(client)
        let settingsView = SettingsView(state: state)
        #expect(!settingsView.voiceBusy)

        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": false, "audio_on": false, "task_active": true, "provider": .string(LiveProviders.qwenDirect),
        ]))
        #expect(state.drainingLiveTask)
        #expect(settingsView.voiceBusy)

        client.handle(Envelope(type: EventType.liveState, ts: 2, data: [
            "on": false, "audio_on": false, "task_active": false, "provider": .string(LiveProviders.qwenDirect),
        ]))
        #expect(!state.drainingLiveTask)
        #expect(!settingsView.voiceBusy)
        client.close()
    }

    @MainActor @Test("connect() returning early on missing disclosure stops already-open hardware mic while keeping wantsLive")
    func connectMissingDisclosureStopsOpenMic() throws {
        let suite = "ConvergenceDisclosure.\(UUID().uuidString)"
        let store = try #require(UserDefaults(suiteName: suite))
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store, microphones: EmptyMics())
        state.onboarded = true
        state.consent = Disclosure.Consent(accepted: [])
        var showedDisclosure = 0
        state.showDisclosure = { showedDisclosure += 1 }
        state.live = true
        state.wantsLive = true

        state.connect()
        #expect(showedDisclosure == 1)
        #expect(!state.live)
        #expect(state.wantsLive)
    }
}
