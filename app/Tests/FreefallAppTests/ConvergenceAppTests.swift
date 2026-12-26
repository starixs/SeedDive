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

    @MainActor @Test("Offline clearMemory defers explicit clear=true until connect while empty enabled memory stays enabled")
    func offlineClearAndEmptyEnabledMemoryContract() throws {
        let suite = "ConvergenceMemory.\(UUID().uuidString)"
        let store = try #require(UserDefaults(suiteName: suite))
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store, microphones: EmptyMics())
        state.companion.memoryEnabled = true

        // 1. Offline clearMemory sets pendingMemoryClear instead of silently no-oping.
        state.clearMemory()
        #expect(state.pendingMemoryClear)

        // 2. When connected, sendMemory flushes clear=true with enabled=true, then clears pendingMemoryClear.
        var cfg = SessionConfig()
        cfg.captureEnabled = false
        cfg.inputTap = false
        let client = ClientSession(config: cfg)
        let sent = SendBox()
        client.connection.sentTap = { sent.items.append($0) }
        client.opened()
        client.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: ["session": "s1"]))
        state.session = client
        state.status = .connected

        state.sendMemory()
        #expect(!state.pendingMemoryClear)
        state.sendMemory()

        let memEvents = sent.items.filter { $0.type == EventType.memorySet }
        #expect(memEvents.count == 2)
        if case .object(let d0) = memEvents[0].data {
            #expect(d0["text"] == .string(""))
            #expect(d0["enabled"] == .bool(true))
            #expect(d0["clear"] == .bool(true))
        } else { Issue.record("Expected object payload") }
        if case .object(let d1) = memEvents[1].data {
            #expect(d1["text"] == .string(""))
            #expect(d1["enabled"] == .bool(true))
            #expect(d1["clear"] == nil)
        } else { Issue.record("Expected object payload") }
        client.close()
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

private final class SendBox: @unchecked Sendable {
    var items: [Envelope] = []
}
