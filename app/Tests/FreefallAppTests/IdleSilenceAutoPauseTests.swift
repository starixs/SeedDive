import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallClient
import FreefallCore

private final class IdleTestMic: MicrophoneStreaming {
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
struct IdleSilenceAutoPauseTests {
    private func makeOfficialState(
        store: UserDefaults,
        mic: IdleTestMic
    ) -> (AppState, ClientSession, [Envelope], () -> [Envelope]) {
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
        return (state, client, sent, { sent })
    }

    @Test func idlePauseDefaultsToFiveMinutesAndPersistsValidChoices() {
        let suite = "IdleSilenceAutoPauseTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let initial = AppState(store: store, mic: IdleTestMic(), edition: .official)
        #expect(initial.idlePauseMinutes == 5)
        #expect(AppState.idlePauseOptions.map(\.minutes) == [0, 1, 3, 5, 10])

        initial.idlePauseMinutes = 3
        let reloaded = AppState(store: store, mic: IdleTestMic(), edition: .official)
        #expect(reloaded.idlePauseMinutes == 3)

        reloaded.idlePauseMinutes = 0
        let disabled = AppState(store: store, mic: IdleTestMic(), edition: .official)
        #expect(disabled.idlePauseMinutes == 0)

        store.set(99, forKey: "idlePauseMinutes")
        let fallback = AppState(store: store, mic: IdleTestMic(), edition: .official)
        #expect(fallback.idlePauseMinutes == 5)
    }

    @Test func silenceTimeoutAutoPausesListeningTriggersAutoDismissAndResumesOnInvoke() {
        let suite = "IdleSilenceAutoPauseTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = IdleTestMic()
        let (state, client, _, sent) = makeOfficialState(store: store, mic: mic)
        var scheduled: [(TimeInterval, DispatchWorkItem)] = []
        state.scheduleIdlePause = { delay, work in scheduled.append((delay, work)) }

        let island = IslandSession(state: state)
        island.send(.invoke)
        #expect(state.live && !state.liveReady && scheduled.isEmpty)

        // Brain confirms live session is ready -> arms 5-minute (300s) idle pause timer.
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        #expect(state.liveReady)
        #expect(scheduled.count == 1)
        #expect(scheduled[0].0 == 300)

        // Fire the idle silence timeout.
        scheduled[0].1.perform()
        island.refresh()
        #expect(!state.live)
        #expect(state.listeningPaused)
        #expect(state.pausedByIdleSilence)
        #expect(mic.stops == 1)
        #expect(sent().last?.type == EventType.liveStop)
        #expect(island.phase == .listening)
        #expect(island.armedTimeout == island.pausedDismissDelay)

        // Explicit invoke lifts pause and clears the idle-silence flag.
        island.send(.invoke)
        #expect(state.live)
        #expect(!state.listeningPaused)
        #expect(!state.pausedByIdleSilence)
    }

    @Test func voiceSpeechAndTranscriptResetCountdownWhileAmbientNoiseDoesNot() {
        let suite = "IdleSilenceAutoPauseTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = IdleTestMic()
        let (state, client, _, _) = makeOfficialState(store: store, mic: mic)
        var now: TimeInterval = 100
        state.audioClock = { now }
        var scheduled: [(TimeInterval, DispatchWorkItem)] = []
        state.scheduleIdlePause = { delay, work in scheduled.append((delay, work)) }

        state.setLive(true)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        #expect(scheduled.count == 1)
        let firstWork = scheduled[0].1

        // Quiet background hum (< threshold) does NOT reset the timer.
        now = 120
        mic.onLevel?(0.05)
        RunLoop.main.run(until: Date().addingTimeInterval(0.02))
        #expect(scheduled.count == 1 && !firstWork.isCancelled)

        // Meaningful voice energy resets the timer and cancels the earlier work item.
        now = 125
        mic.onLevel?(0.35)
        RunLoop.main.run(until: Date().addingTimeInterval(0.02))
        #expect(scheduled.count == 2 && firstWork.isCancelled)

        // Live transcript also resets the timer.
        now = 140
        client.handle(Envelope(type: EventType.liveTranscript, ts: 2, data: [
            "role": "user", "text": "打开设置", "final": true
        ]))
        #expect(scheduled.count == 3 && scheduled[1].1.isCancelled)
    }

    @Test func activeTaskAllowsIdleAutoPauseWhileTypingApprovalAndOffSuppressIt() {
        let suite = "IdleSilenceAutoPauseTests.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = IdleTestMic()
        let (state, client, _, sent) = makeOfficialState(store: store, mic: mic)
        var scheduled: [(TimeInterval, DispatchWorkItem)] = []
        state.scheduleIdlePause = { delay, work in scheduled.append((delay, work)) }

        let island = IslandSession(state: state)
        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        #expect(scheduled.count == 1 && !scheduled[0].1.isCancelled)

        // Entering in-place typing cancels the idle silence timer.
        island.send(.edit)
        #expect(island.phase == .typing)
        #expect(scheduled[0].1.isCancelled)

        // Exiting typing re-arms a fresh countdown.
        island.toggleEditing()
        #expect(island.phase == .listening)
        #expect(scheduled.count == 2 && !scheduled[1].1.isCancelled)

        // Active task keeps idle silence armed so long-running tasks can auto-mute without aborting.
        state.label = .working
        #expect(!scheduled[1].1.isCancelled)

        // Firing the idle silence timer during an active task sends live.stop(keep_task: true)
        // and mutes the mic without emitting NACK or collapsing the working island.
        scheduled[1].1.perform()
        island.refresh()
        #expect(!state.live)
        #expect(state.listeningPaused)
        #expect(state.pausedByIdleSilence)
        #expect(mic.stops == 1)
        #expect(island.phase == .working)
        let stopEvent = sent().last
        #expect(stopEvent?.type == EventType.liveStop)
        #expect((try? stopEvent?.payload(LiveStop.self).keep_task) == true)
        #expect(!sent().contains { $0.type == EventType.inputNack })

        // Re-opening live while task is still running resumes listening and re-arms timer on live.state(on: true).
        island.toggleLive()
        #expect(state.live && !state.listeningPaused && !state.pausedByIdleSilence)
        client.handle(Envelope(type: EventType.liveState, ts: 1.5, data: [
            "on": false, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        client.handle(Envelope(type: EventType.liveState, ts: 2, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        #expect(scheduled.count == 3 && !scheduled[2].1.isCancelled)

        // Pending confirmation suppresses idle pause.
        state.overlay.model.requestConfirm(id: "c1", summary: "确认点击", countdown: 10)
        #expect(scheduled[2].1.isCancelled)
        state.overlay.model.answerConfirm(false)
        #expect(scheduled.count == 4 && !scheduled[3].1.isCancelled)

        // Setting idlePauseMinutes to 0 disables idle pause completely.
        state.idlePauseMinutes = 0
        #expect(scheduled[3].1.isCancelled)
        #expect(scheduled.count == 4)
    }
}
