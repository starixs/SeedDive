import AppKit
import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallClient
import FreefallCore

private final class DecoupleTestMic: MicrophoneStreaming {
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
struct AudioStopDecouplingTests {
    private func makeSkydiveSession(
        store: UserDefaults,
        mic: DecoupleTestMic
    ) -> (IslandSession, AppState, ClientSession, () -> [Envelope]) {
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

        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.recordInputOnly = true
        cfg.captureEnabled = false
        cfg.inputTap = false
        let client = ClientSession(config: cfg, overlay: state.overlay)
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }
        state.session = client
        state.wire(client)
        state.status = .connected
        state.arkFrameReady = true
        let island = IslandSession(state: state)
        return (island, state, client, { sent })
    }

    @Test func pauseListeningDuringActiveSkydiveTaskDoesNotHaltOrNackAndReceivesFinalReply() throws {
        let suite = "AudioStopDecouplingTests.pause.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = DecoupleTestMic()
        let (island, state, client, sent) = makeSkydiveSession(store: store, mic: mic)
        defer { client.close() }

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        #expect(state.live && state.liveReady && mic.starts == 1)

        // Brain enters Working and dispatches an in-flight command.
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Working"]))
        client.handle(Envelope(type: EventType.commands, ts: 2.1, data: [
            "cmds": [["cmd_id": "c_1", "line": "wait 500", "mode": "drive"]]
        ]))
        island.refresh()
        #expect(client.inputUnfinished)
        #expect(island.phase == .working)

        // User clicks Pause Listening on the island while task is running.
        island.toggleLive()
        island.refresh()
        #expect(!state.live)
        #expect(state.listeningPaused)
        #expect(mic.stops == 1)
        #expect(client.hasDrainingLive)
        #expect(client.inputUnfinished, "Pausing listening must NOT halt in-flight desktop commands")
        #expect(island.phase == .working, "Island stays on working while task finishes")
        #expect(!sent().contains { $0.type == EventType.inputNack })
        let stopPayload = try sent().last(where: { $0.type == EventType.liveStop })?.payload(LiveStop.self)
        #expect(stopPayload?.keep_task == true)

        // Brain acknowledges audio stop with live.state(on: false) -> still does NOT halt task.
        client.handle(Envelope(type: EventType.liveState, ts: 2.2, data: [
            "on": false, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        #expect(client.inputUnfinished)
        #expect(client.hasDrainingLive)

        // Subsequent command from the continuing task is accepted (not rejected stale_target).
        client.handle(Envelope(type: EventType.commands, ts: 2.3, data: [
            "cmds": [["cmd_id": "c_2", "line": "wait 500", "mode": "drive"]]
        ]))
        #expect(client.queue.count == 1)

        // Final agent reply arrives while mic is off -> displayed on island!
        client.handle(Envelope(type: EventType.liveTranscript, ts: 3.0, data: [
            "role": "agent", "text": "任务已完成", "final": true
        ]))
        #expect(state.answer == "任务已完成")

        // Task completes with label Listening -> draining state clears cleanly.
        client.handle(Envelope(type: EventType.labelUpdated, ts: 3.1, data: ["label": "Listening"]))
        island.refresh()
        #expect(!client.hasDrainingLive)
        #expect(island.phase == .reply)
    }

    @Test func resumeListeningAndExplicitStopWorkMidTaskAfterPause() throws {
        let suite = "AudioStopDecouplingTests.resume.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = DecoupleTestMic()
        let (island, state, client, sent) = makeSkydiveSession(store: store, mic: mic)
        defer { client.close() }

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Working"]))
        island.refresh()
        #expect(island.phase == .working)

        // Pause listening mid-task.
        island.toggleLive()
        island.refresh()
        #expect(!state.live && client.hasDrainingLive && island.phase == .working)

        // Resume listening mid-task -> re-opens mic without losing .working phase.
        island.toggleLive()
        island.refresh()
        #expect(state.live && mic.starts == 2 && island.phase == .working)
        #expect(sent().last?.type == EventType.liveStart)

        // Brain acks paused off then resumed on.
        client.handle(Envelope(type: EventType.liveState, ts: 2.1, data: [
            "on": false, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        client.handle(Envelope(type: EventType.liveState, ts: 2.2, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        #expect(state.live && state.liveReady)

        // Pause again, then explicitly click Stop Task -> sends user-input NACK!
        island.toggleLive()
        #expect(!state.live && client.hasDrainingLive)
        island.send(.stop)
        let nack = try sent().last(where: { $0.type == EventType.inputNack })?.payload(InputNack.self)
        #expect(nack?.scope == .userInput)
    }

    @Test func systemSleepStillPerformsHardLiveStopWithoutKeepTask() throws {
        let suite = "AudioStopDecouplingTests.sleep.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = DecoupleTestMic()
        let (island, state, client, sent) = makeSkydiveSession(store: store, mic: mic)
        defer { client.close() }

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Working"]))

        state.handleSystemSleep()
        #expect(!state.live && !client.hasDrainingLive)
        let stopPayload = try sent().last(where: { $0.type == EventType.liveStop })?.payload(LiveStop.self)
        #expect(stopPayload?.keep_task == nil)
    }

    @Test func hardStopsStillFireWhenTaskIsDrainingAfterPause() throws {
        let suite = "AudioStopDecouplingTests.drainingHardStop.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = DecoupleTestMic()
        let (island, state, client, sent) = makeSkydiveSession(store: store, mic: mic)
        defer { client.close() }

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Working"]))
        client.handle(Envelope(type: EventType.commands, ts: 2.1, data: [
            "cmds": [["cmd_id": "c_drain", "line": "wait 500", "mode": "drive"]]
        ]))

        // Pause listening while task is running -> draining mode active.
        island.toggleLive()
        #expect(!state.live && client.hasDrainingLive && client.inputUnfinished)

        // System sleep while muted + draining MUST hard-stop the draining task (keep_task == nil) and halt commands!
        state.handleSystemSleep()
        #expect(!client.hasDrainingLive)
        #expect(!client.inputUnfinished)
        let stopPayload = try sent().last(where: { $0.type == EventType.liveStop })?.payload(LiveStop.self)
        #expect(stopPayload?.keep_task == nil)
    }

    @Test func resumeMidTaskKeepsDrainingProviderAcrossRttWindowAndApprovalPreservesDraining() {
        let suite = "AudioStopDecouplingTests.rtt.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = DecoupleTestMic()
        let (island, state, client, _) = makeSkydiveSession(store: store, mic: mic)
        defer { client.close() }

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        // Brain shows approval card while label is Waiting -> pausing mic MUST keep drainingLiveProvider.
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Waiting"]))
        client.handle(Envelope(type: EventType.confirmRequest, ts: 2.1, data: [
            "confirm_id": "cf_1", "cmd_id": "c_1", "summary": "确认点击", "countdown_s": 10
        ]))
        island.toggleLive()
        #expect(!state.live && client.hasDrainingLive)
        client.handle(Envelope(type: EventType.liveState, ts: 2.2, data: [
            "on": false, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        #expect(client.hasDrainingLive)
        state.overlay.model.answerConfirm(false)

        // During active work, resuming mic keeps hasDrainingLive true across the RTT until live.state(on: true) lands.
        client.handle(Envelope(type: EventType.labelUpdated, ts: 3, data: ["label": "Working"]))
        island.toggleLive()
        #expect(state.live && client.hasDrainingLive, "Must retain draining provider across startLive RTT window")
        client.handle(Envelope(type: EventType.liveState, ts: 3.1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        #expect(state.live && state.liveReady && !client.hasDrainingLive)
    }

    @Test func idlePauseDoesNotPolluteLaterTypedTaskAndGenericProviderClearsLive() {
        let suite = "AudioStopDecouplingTests.idleClean.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = DecoupleTestMic()
        let (island, state, client, _) = makeSkydiveSession(store: store, mic: mic)
        defer { client.close() }

        // Idle pause + off ack clears lastAudioPausedProvider so later typed task does not inherit drainingLiveProvider.
        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        island.toggleLive()
        client.handle(Envelope(type: EventType.liveState, ts: 1.5, data: [
            "on": false, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Thinking"]))
        #expect(!client.hasDrainingLive)
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2.5, data: ["label": "Listening"]))

        // Unexpected disconnect while draining halts queued commands and clears stuck working state.
        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 3, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 3.1, data: ["label": "Working"]))
        client.handle(Envelope(type: EventType.commands, ts: 3.2, data: [
            "cmds": [["cmd_id": "c_disc", "line": "wait 500", "mode": "drive"]]
        ]))
        island.toggleLive()
        client.handle(Envelope(type: EventType.liveState, ts: 3.3, data: [
            "on": false, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        client.handle(Envelope(type: EventType.liveState, ts: 3.4, data: [
            "on": false, "provider": .string(LiveProviders.raixisSkydive), "error": "live session closed"
        ]))
        #expect(!client.inputUnfinished && !client.hasDrainingLive && state.label == .idle && state.answerIsProblem)

        // Generic live provider (Gemini Live) clears client.live on keepTask pause.
        client.startLive(provider: LiveProviders.appDefault)
        client.handle(Envelope(type: EventType.liveState, ts: 4, data: [
            "on": true, "provider": .string(LiveProviders.appDefault)
        ]))
        #expect(client.live?.provider == LiveProviders.appDefault)
        client.stopLive(keepTask: true)
        #expect(client.live == nil)
    }

    @Test func explicitTaskActivePreservesDrainingAndWorkingAcrossIntermediateListeningAndRetiresOnTaskInactive() {
        let suite = "AudioStopDecouplingTests.explicit.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = DecoupleTestMic()
        let (island, state, client, _) = makeSkydiveSession(store: store, mic: mic)
        defer { client.close() }
        var skydiveStoppedCount = 0
        let prevStopped = client.events.skydiveStopped
        client.events.skydiveStopped = {
            skydiveStoppedCount += 1
            prevStopped()
        }

        // Start QwenDirect live, begin Step 1, pause mic with keep_task=true.
        client.startLive(provider: LiveProviders.qwenDirect)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.qwenDirect)
        ]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Working"]))
        island.refresh()
        #expect(island.phase == .working)

        client.stopLive(keepTask: true)
        client.handle(Envelope(type: EventType.liveState, ts: 2.1, data: [
            "on": false, "audio_on": false, "task_active": true,
            "provider": .string(LiveProviders.qwenDirect)
        ]))
        island.refresh()
        #expect(client.hasDrainingLive)
        #expect(client.hasExplicitDrainingTask)
        #expect(state.drainingLiveTask)
        #expect(island.phase == .working)
        #expect(state.canStop)
        #expect(skydiveStoppedCount == 0)

        // Intermediate Listening between Step 1 and Step 2 halts local one-shot state
        // WITHOUT clearing drainingLiveProvider, drainingLiveTask, or firing skydiveStopped.
        client.handle(Envelope(type: EventType.commands, ts: 2.2, data: [
            "cmds": [["cmd_id": "c_step1", "line": "wait 500", "mode": "drive"]]
        ]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2.3, data: ["label": "Listening"]))
        island.refresh()
        #expect(!client.inputUnfinished, "Intermediate Listening still halts one-shot click/held state per ADR 0001")
        #expect(client.hasDrainingLive)
        #expect(client.hasExplicitDrainingTask)
        #expect(state.drainingLiveTask)
        #expect(island.phase == .working, "Island must remain working across inter-step Listening while task_active=true")
        #expect(state.canStop)
        #expect(skydiveStoppedCount == 0)

        // Step 2 command still accepted, followed by final answer and explicit task_active=false retirement.
        client.handle(Envelope(type: EventType.commands, ts: 2.4, data: [
            "cmds": [["cmd_id": "c_step2", "line": "wait 500", "mode": "drive"]]
        ]))
        #expect(client.inFlight?.cmd_id == "c_step2" && client.inputUnfinished)
        client.handle(Envelope(type: EventType.liveTranscript, ts: 2.5, data: [
            "role": "agent", "text": "两步都已完成", "final": true
        ]))
        #expect(state.answer == "两步都已完成")

        client.handle(Envelope(type: EventType.liveState, ts: 2.6, data: [
            "on": false, "audio_on": false, "task_active": false,
            "provider": .string(LiveProviders.qwenDirect)
        ]))
        island.refresh()
        #expect(!client.hasDrainingLive)
        #expect(!client.hasExplicitDrainingTask)
        #expect(!state.drainingLiveTask)
        #expect(skydiveStoppedCount == 1)
        #expect(island.phase == .reply)
    }

    @Test func rapidIdlePauseResumeAndLateDrainingRetirementDoNotKillNewLiveStart() {
        let suite = "AudioStopDecouplingTests.rapidResume.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = DecoupleTestMic()
        let (island, state, client, _) = makeSkydiveSession(store: store, mic: mic)
        defer { client.close() }
        var skydiveStoppedCount = 0
        let prevStopped = client.events.skydiveStopped
        client.events.skydiveStopped = {
            skydiveStoppedCount += 1
            prevStopped()
        }

        // Case A: Idle pause followed immediately by startLive before live.state(on: false) arrives.
        client.startLive(provider: LiveProviders.qwenDirect)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.qwenDirect)
        ]))
        client.stopLive(keepTask: true)
        client.startLive(provider: LiveProviders.qwenDirect)
        client.handle(Envelope(type: EventType.liveState, ts: 1.1, data: [
            "on": false, "provider": .string(LiveProviders.qwenDirect)
        ]))
        #expect(skydiveStoppedCount == 0, "Stale idle-pause ack after immediate resume must not fire skydiveStopped")
        client.handle(Envelope(type: EventType.liveState, ts: 1.2, data: [
            "on": true, "provider": .string(LiveProviders.qwenDirect)
        ]))
        #expect(client.live?.provider == LiveProviders.qwenDirect)

        // Case B: Explicit draining -> user resumes mic -> late clean task_active=false lands before on=true.
        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 2, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2.1, data: ["label": "Working"]))
        island.toggleLive()
        client.handle(Envelope(type: EventType.liveState, ts: 2.2, data: [
            "on": false, "audio_on": false, "task_active": true,
            "provider": .string(LiveProviders.raixisSkydive)
        ]))
        #expect(client.hasExplicitDrainingTask)

        // User resumes listening right as Brain finishes the old draining task.
        island.toggleLive()
        #expect(state.live)
        client.handle(Envelope(type: EventType.liveState, ts: 2.3, data: [
            "on": false, "audio_on": false, "task_active": false,
            "provider": .string(LiveProviders.raixisSkydive)
        ]))
        #expect(state.live, "Late clean draining retirement must not cancel a newly requested live start")
        #expect(!client.hasDrainingLive)
        client.handle(Envelope(type: EventType.liveState, ts: 2.4, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)
        ]))
        #expect(state.live && state.liveReady)
    }
}
