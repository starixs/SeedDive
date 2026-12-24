import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallClient
import FreefallCore

private final class SleepTestMic: MicrophoneStreaming {
    var deviceID: UInt32?
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var hasInputDevice = true
    var starts = 0
    var stops = 0
    func start() throws { starts += 1 }
    func stop() { stops += 1 }
}

@MainActor
struct SleepAndStartCancelTests {
    @Test func systemSleepPausesActiveListeningWithoutAutoResume() {
        let suite = "SleepAndStartCancelTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = SleepTestMic()
        let state = AppState(store: store, mic: mic, edition: .official)
        state.onboarded = true
        state.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "u@example.com", displayName: "User", credits: 100,
            realtimeAvailable: true, skydiveAvailable: true
        ))
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        state.recordReadiness = { _ in }
        state.startAudioWatch = { _ in { } }

        let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }
        state.session = client
        state.wire(client)
        state.status = .connected
        state.arkFrameReady = true

        state.setLive(true)
        #expect(state.live && !state.listeningPaused && mic.starts == 1)

        state.handleSystemSleep()
        #expect(!state.live)
        #expect(state.listeningPaused)
        #expect(mic.stops == 1)
        #expect(sent.last?.type == EventType.liveStop)
        #expect(!state.canInvokeLive)
    }

    @Test func pausingDuringAwaitingLiveStartCancelsImmediatelyAndEntersPausedState() {
        let suite = "SleepAndStartCancelTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = SleepTestMic()
        let state = AppState(store: store, mic: mic, edition: .official)
        state.onboarded = true
        state.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "u@example.com", displayName: "User", credits: 100,
            realtimeAvailable: true, skydiveAvailable: true
        ))
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        state.recordReadiness = { _ in }
        state.startAudioWatch = { _ in { } }
        state.status = .connecting

        let island = IslandSession(state: state)
        island.send(.invoke)
        #expect(state.awaitingLiveStart && !state.live)

        island.toggleLive()
        #expect(!state.awaitingLiveStart)
        #expect(!state.live)
        #expect(state.listeningPaused)
        #expect(mic.starts == 0)
    }

    @Test func systemSleepWhileIdleDoesNotMutatePausedState() {
        let suite = "SleepAndStartCancelTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = SleepTestMic()
        let state = AppState(store: store, mic: mic, edition: .official)
        #expect(!state.live && !state.listeningPaused)

        state.handleSystemSleep()
        #expect(!state.live && !state.listeningPaused && mic.stops == 0)
    }
}
