import Foundation
@testable import FreefallClient
@testable import FreefallCore
import Testing
@testable import FreefallApp

private struct MicFailure: Error {}

private final class FakeMic: MicrophoneStreaming {
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var deviceID: UInt32?
    var hasInputDevice = true
    var startError: Error?
    private(set) var starts = 0
    private(set) var stops = 0

    func start() throws {
        starts += 1
        if let startError { throw startError }
    }

    func stop() { stops += 1 }

    func emit(_ data: Data = Data([0, 0])) { onChunk?(data) }
}

@MainActor
private func watchState(_ mic: FakeMic) -> AppState {
    KeychainStore.service = "com.starixs.StarDive.listening-watch-tests"
    let suite = "com.starixs.StarDive.listening-watch-tests"
    let store = UserDefaults(suiteName: suite)!
    store.removePersistentDomain(forName: suite)
    let s = AppState(store: store, mic: mic, edition: .openSource)
    s.keyIsSaved = { _ in false }
    s.chatgptSignIn = .chatgpt
    s.agentAccounts = [.codex: .signedIn, .claude: .missing, .antigravity: .missing]
    s.speechModel = ""
    s.provider = "OpenAI"
    s.model = "gpt-6-luna"
    s.captureMode = .screen
    s.voiceOn = true
    s.consent = Disclosure.Consent(accepted: Set(s.recipients(includeLive: true)))
    s.startAudioWatch = { _ in { } }  // no timer in tests: tests call the check directly
    s.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
    s.recordReadiness = { _ in }
    s.session = ClientSession(config: SessionConfig())
    s.status = .connected
    return s
}

// MARK: - Pure watchdog

@Test func watchWarnsOnceAfterNoAudioAndRecoversWhenAudioReturns() {
    var watch = MicrophoneAudioWatch(timeout: 2)
    watch.start(now: 10)
    let beforeTimeout = watch.check(now: 11.9)
    #expect(!beforeTimeout)
    let first = watch.check(now: 12)
    #expect(first)
    let repeatTick = watch.check(now: 15)
    #expect(!repeatTick, "one warning per stall, not one per tick")
    let recovered = watch.pcm(now: 16)
    #expect(recovered, "audio ends the warned stall")
    let again = watch.pcm(now: 16.1)
    #expect(!again, "normal audio after recovery is not another recovery")
    let early = watch.check(now: 17.9)
    #expect(!early)
    let nextStall = watch.check(now: 18.1)
    #expect(nextStall, "a new stall warns again once")
}

@Test func watchIgnoresAudioAfterStopAndTracksQuietPCMAsAudio() {
    var watch = MicrophoneAudioWatch(timeout: 2)
    watch.start(now: 0)
    let quiet = watch.pcm(now: 1)
    #expect(!quiet, "silent PCM still counts: it is a callback")
    let quietTick = watch.check(now: 2.9)
    #expect(!quietTick)
    let stalled = watch.check(now: 3.0)
    #expect(stalled)
    watch.stop()
    let stopped = watch.check(now: 10)
    #expect(!stopped)
    let late = watch.pcm(now: 10.1)
    #expect(!late, "late PCM after stop is ignored")
    watch.start(now: 20)
    let freshTick = watch.check(now: 21.9)
    #expect(!freshTick)
    let stalledAgain = watch.check(now: 22)
    #expect(stalledAgain)
}

@MainActor @Test(arguments: [false, true], [0, 3])
func menuBarShowsMissingAudioWithTheCompanionHidden(live: Bool, packets: Int) {
    let mic = FakeMic()
    let state = watchState(mic)
    var now: TimeInterval = 10
    state.audioClock = { now }
    state.showBuddy = false
    state.draft = packets == 0 ? "" : "Keep this draft"
    let draft = state.draft
    if live { state.setLive(true) } else { state.startListening() }
    let popover = AgentIsland(state: state)
    let title = state.menuBarTitle
    let disclosure = state.sendingText
    let accessible = state.menuBarAccessibilityLabel
    var updates = 0
    let observer = state.observeMenuBar { updates += 1 }
    defer { observer.cancel() }
    let initial = updates
    for _ in 0..<packets {
        now += 0.25
        mic.emit()
    }
    now += 1.75
    state.checkMicrophoneAudio()
    #expect(popover.statusText.0 == "Listening")
    #expect(accessible == "StarDive, \(BuddyState.listening.localizedWord). \(disclosure)")
    #expect(updates == initial)

    now += 0.25
    state.checkMicrophoneAudio()
    state.checkMicrophoneAudio()  // No repeat notification on the next check.
    #expect(updates == initial + 1)
    #expect(popover.statusText.0 == AppState.noAudioWarning)
    #expect(state.menuBarAccessibilityLabel == "StarDive, \(AppState.noAudioWarning). \(disclosure)")
    #expect(state.menuBarActivity.isActive)
    #expect(state.menuBarTitle == title && state.sendingText == disclosure)

    mic.emit()  // Even silent PCM means packets are arriving again.
    #expect(updates == initial + 2)
    #expect(popover.statusText.0 == "Listening")
    #expect(state.menuBarAccessibilityLabel == accessible)
    #expect(state.draft == draft)
    if live { state.endLive(notify: false) } else { state.stopListening() }
    #expect(popover.statusText.0 == "Ready")
}

@MainActor @Test func menuBarKeepsTaskAndConnectionStatusDuringAMicrophoneStall() {
    let state = watchState(FakeMic())
    var now: TimeInterval = 0
    state.audioClock = { now }
    state.setLive(true)
    now = 2
    state.checkMicrophoneAudio()
    let popover = AgentIsland(state: state)
    for label in [BuddyState.waiting, .working, .thinking, .paused] {
        state.label = label
        #expect(popover.statusText.0 == label.word)
        #expect(state.menuBarAccessibilityLabel == "StarDive, \(label.localizedWord). \(state.sendingText)")
    }
    state.label = .listening
    #expect(popover.statusText.0 == AppState.noAudioWarning)
    state.status = .connecting
    #expect(popover.statusText.0 == "Connecting")
    #expect(state.menuBarAccessibilityLabel == "StarDive")
    state.status = .connected
    #expect(state.menuBarAccessibilityLabel.contains(AppState.noAudioWarning))
    state.endLive(notify: false)
    #expect(popover.statusText.0 == "Ready")
    #expect(state.menuBarAccessibilityLabel == "StarDive. \(state.sendingText)")
}

// MARK: - Push to talk

@MainActor @Test func pushToTalkWarnsWhenNoPCMArrivesAndClearsOnRecovery() {
    let mic = FakeMic()
    let state = watchState(mic)
    var now: TimeInterval = 100
    state.audioClock = { now }

    state.startListening()
    #expect(state.listening && mic.starts == 1)
    #expect(state.overlay.model.state == .listening)

    now += 2.1
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.state == .error)
    #expect(state.overlay.model.labelText == AppState.noAudioWarning)

    // Still stalled: no repeated warning.
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.labelText == AppState.noAudioWarning)

    // Silent PCM still counts and clears the warning back to Listening.
    mic.emit(Data(repeating: 0, count: 1920))
    #expect(state.overlay.model.state == .listening)
    now += 1
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.state == .listening)

    state.stopListening()
    #expect(!state.listening && mic.stops == 1)
    #expect(state.overlay.model.state == .thinking)
}

@MainActor @Test func shortPressStopsWithoutWarningAndLateCallbackIsIgnored() {
    let mic = FakeMic()
    let state = watchState(mic)
    var now: TimeInterval = 10
    state.audioClock = { now }

    state.startListening()
    let oldChunk = mic.onChunk
    now += 1
    state.stopListening()
    #expect(state.overlay.model.state == .thinking)

    now += 5
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.state == .thinking, "a stopped short press never warns")

    state.startListening()
    now += 0.5
    oldChunk?(Data([0, 0]))  // late callback from the earlier capture run
    now += 1.6  // 2.1 s since the new run started, with no new-run PCM
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.state == .error)
    #expect(state.overlay.model.labelText == AppState.noAudioWarning)
    state.stopListening()
}

@MainActor @Test func failedMicStartDoesNotLeaveTheWatchRunning() {
    let mic = FakeMic()
    mic.startError = MicFailure()
    let state = watchState(mic)
    var now: TimeInterval = 0
    state.audioClock = { now }

    state.startListening()
    #expect(!state.listening)
    #expect(state.overlay.model.state == .error)
    #expect(state.overlay.model.labelText == "Microphone unavailable")

    now += 5
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.labelText == "Microphone unavailable")
}

// MARK: - Live

@MainActor @Test func liveWarnsRecoversAndWarnsAgainOnANewStall() {
    let mic = FakeMic()
    let state = watchState(mic)
    var now: TimeInterval = 50
    state.audioClock = { now }

    state.setLive(true)
    #expect(state.live && mic.starts == 1)

    now += 2.1
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.state == .error)
    #expect(state.overlay.model.labelText == AppState.noAudioWarning)

    mic.emit(Data(repeating: 0, count: 1920))
    #expect(state.overlay.model.state == .listening)

    // The stream stalls again after recovering: warn once more.
    now += 2.1
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.state == .error)
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.state == .error)

    state.endLive(notify: false)
    #expect(!state.live && mic.stops == 1)
    #expect(state.overlay.model.state == .idle)
    now += 5
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.state == .idle, "ended Live never warns")
}

@MainActor @Test func modeChangeThatEndsLiveStopsTheWatch() {
    let mic = FakeMic()
    let state = watchState(mic)
    var now: TimeInterval = 100
    state.audioClock = { now }
    state.autoStartBrain = true
    state.brainURL = "ws://127.0.0.1:8765/v1/session"
    state.ensureBrain = { _, done in done(.failed("The brain could not start.")) }

    state.setLive(true)
    #expect(state.live && mic.starts == 1)

    state.mode = .guide  // closes the session and reconnects; the brain fails
    #expect(!state.live && mic.stops == 1)

    now += 5
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.labelText != AppState.noAudioWarning)
}

// MARK: - A stall that goes on (review round 2)

/// The overlay's own 4 s error reset, run through its real code path.
@MainActor
private func runOverlayErrorReset(_ state: AppState) {
    state.overlay.model.advance(pointer: .zero, now: BuddyModel.now + 5)
}

@MainActor @Test func liveStaysWarnedThroughTheOverlayResetAndThenStops() {
    let mic = FakeMic()
    let state = watchState(mic)
    var now: TimeInterval = 100
    state.audioClock = { now }
    state.setLive(true)

    now += 2.1
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.labelText == AppState.noAudioWarning)

    runOverlayErrorReset(state)
    #expect(state.overlay.model.state == .idle)  // the reset ran
    now += 0.25
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.state == .error, "the warning stays while the stall goes on")
    #expect(state.overlay.model.labelText == AppState.noAudioWarning)
    #expect(state.live && mic.stops == 0)

    now = 100 + AppState.micStopAfter - 0.1
    state.checkMicrophoneAudio()
    #expect(state.live, "not stopped before micStopAfter")

    now = 100 + AppState.micStopAfter
    state.checkMicrophoneAudio()
    #expect(!state.live && mic.stops == 1, "Live ends")
    #expect(state.overlay.model.state == .error)
    #expect(state.overlay.model.labelText == AppState.liveMicStopped)

    now += 30
    state.checkMicrophoneAudio()  // stopped: nothing more
    #expect(mic.stops == 1)
}

@MainActor @Test func pushToTalkStaysWarnedThroughTheOverlayResetAndThenStops() {
    let mic = FakeMic()
    let state = watchState(mic)
    var now: TimeInterval = 10
    state.audioClock = { now }
    state.startListening()

    now += 2.1
    state.checkMicrophoneAudio()
    runOverlayErrorReset(state)
    now += 0.25
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.labelText == AppState.noAudioWarning)

    now = 10 + AppState.micStopAfter
    state.checkMicrophoneAudio()
    #expect(!state.listening && mic.stops == 1, "push to talk stops listening")
    #expect(state.overlay.model.labelText == AppState.talkMicStopped)
}

@MainActor @Test func soundAfterTheOverlayResetShowsListeningAgain() {
    let mic = FakeMic()
    let state = watchState(mic)
    var now: TimeInterval = 50
    state.audioClock = { now }
    state.setLive(true)

    now += 2.1
    state.checkMicrophoneAudio()
    runOverlayErrorReset(state)
    #expect(state.overlay.model.state == .idle)

    mic.emit(Data(repeating: 0, count: 1920))
    #expect(state.overlay.model.state == .listening, "the mic is hearing again")
    now = 50 + AppState.micStopAfter + 1
    state.checkMicrophoneAudio()
    #expect(state.live, "sound came back: no stop")
    state.endLive(notify: false)
}

@MainActor @Test func theFirstWarningNeverAnswersAPendingConfirmation() {
    let mic = FakeMic()
    let state = watchState(mic)
    var now: TimeInterval = 0
    state.audioClock = { now }
    state.setLive(true)
    var answers: [(String, Bool)] = []
    state.overlay.model.onConfirm = { answers.append(($0, $1)) }

    // The question is already up when the stall is first noticed.
    state.overlay.model.requestConfirm(id: "c1", summary: "Send the email", countdown: 30)
    now += 2.1
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.state == .waiting && state.overlay.model.confirm != nil)
    #expect(answers.isEmpty, "the warning did not answer it")

    // Once the user answers (here: no) and the pill is free, the warning shows.
    state.overlay.model.answerConfirm(false)
    #expect(state.overlay.model.confirm == nil)
    state.overlay.model.set(state: .idle)
    now += 0.25
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.labelText == AppState.noAudioWarning)
    state.endLive(notify: false)
}

@MainActor @Test func aPendingConfirmationIsNeverOverriddenByTheMicState() {
    let mic = FakeMic()
    let state = watchState(mic)
    var now: TimeInterval = 0
    state.audioClock = { now }
    state.setLive(true)

    now += 2.1
    state.checkMicrophoneAudio()
    state.overlay.model.requestConfirm(id: "c1", summary: "Send the email", countdown: 30)
    #expect(state.overlay.model.state == .waiting)

    now += 0.25
    state.checkMicrophoneAudio()  // the warning does not cover the question
    #expect(state.overlay.model.state == .waiting && state.overlay.model.confirm != nil)
    mic.emit(Data(repeating: 0, count: 1920))  // nor does the recovery
    #expect(state.overlay.model.state == .waiting && state.overlay.model.confirm != nil)
    state.endLive(notify: false)
}

@MainActor
private func doubaoIsland(_ mic: FakeMic) -> IslandSession {
    let state = watchState(mic)
    state.provider = Doubao.name
    state.model = Doubao.model
    state.doubaoLive = true
    state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
    state.onboarded = true
    state.arkFrameReady = true
    state.tasks = []
    state.wire(state.session!)
    return IslandSession(state: state)
}

@MainActor @Test
func islandMicKeepsDoubaoListeningAcrossRepliesAndInterruptions() async throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let client = try #require(state.session)
    var sent: [Envelope] = []
    client.connection.sentTap = { sent.append($0) }
    defer { if state.live || state.listening { state.stop() } }
    island.send(.invoke)
    island.send(.invoke)
    try #require(state.live && !state.listening && island.phase == .listening)
    #expect(!state.liveReady && mic.starts == 1)
    #expect(sent.first?.type == EventType.liveStart)
    #expect(sent.first?.data["provider"]?.string == LiveProviders.doubao)
    mic.emit()
    client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
        "on": .bool(true), "provider": .string(LiveProviders.doubao)
    ]))
    try #require(state.liveReady)
    func drain() async {
        await withCheckedContinuation { c in DispatchQueue.main.async { c.resume() } }
    }
    await drain()
    #expect(client.connection.sentFrames == 0)
    for turn in 1...2 {
        client.handle(Envelope(type: EventType.liveActivity, ts: 2, data: [
            "who": .string("user"), "active": .bool(true), "interrupted": .bool(turn == 2)
        ]))
        island.refresh()
        #expect(island.phase == .listening && state.answer == nil)
        mic.emit()
        await drain()
        #expect(client.connection.sentFrames == turn)
        state.label = .thinking
        island.refresh()
        #expect(island.phase == .processing && state.live && state.liveReady)
        state.label = .listening
        client.events.say("第\(turn)轮")
        island.refresh()
        #expect(island.phase == .reply && state.live && state.liveReady)
        island.send(.beginSpeech)
        island.send(.endSpeech)
        #expect(island.phase == .reply && state.answer == "第\(turn)轮")
        #expect(mic.starts == 1 && mic.stops == 0 && !state.listening)
        #expect(state.draft.isEmpty && state.pendingText.isEmpty)
    }
    #expect(sent.map(\.type) == [EventType.liveStart])
    island.send(.stop)
    mic.emit()
    await drain()
    #expect(!state.live && !state.liveReady && mic.stops == 1)
    #expect(client.connection.sentFrames == 2 && island.phase == .hidden)
    #expect(sent.last?.type == EventType.inputNack)
}

@MainActor @Test
func islandMicRespectsDoubaoDisclosureAndLocalSpeech() {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    state.brainReportsVoiceLocal = true
    island.toggleLive()
    #expect(!state.live && !state.listening && mic.starts == 0)
    #expect(island.phase == .problem && state.answerIsProblem)
    state.brainReportsVoiceLocal = false
    state.consent = Disclosure.Consent(accepted: [])
    island.send(.tapSpeech)
    #expect(state.wantsLive && state.needsDisclosure && mic.starts == 0)
    island.send(.stop)
    #expect(!state.wantsLive)
}

@MainActor @Test
func islandLocalTranscriptionOnlyOpensTheMicForASingleExplicitRequest() {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    state.brainReportsVoiceLocal = true
    island.send(.invoke)
    #expect(mic.starts == 0 && island.phase == .ready)
    island.send(.tapSpeech)
    #expect(state.listening && !state.live && mic.starts == 1)
    island.send(.stop)
    #expect(mic.stops == 1 && !state.listening)
}

@MainActor @Test
func islandMicWaitsForAccessAndNeverReopensItself() {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .denied) }
    island.send(.tapSpeech)
    #expect(island.phase == .problem && state.inputProblem?.id == "microphone")
    #expect(mic.starts == 0 && !state.live && !state.listening)
    state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
    state.arkFrameReady = false
    island.send(.tapSpeech)
    #expect(mic.starts == 0 && !state.live && !state.listening)
    state.arkFrameReady = true
    island.refresh()
    #expect(mic.starts == 0)
    island.send(.tapSpeech)
    #expect(mic.starts == 1 && state.live)
    island.send(.stop)
    state.label = .paused
    island.refresh()
    #expect(!state.live && mic.stops == 1 && mic.starts == 1)
    island.send(.invoke)
    #expect(state.live && mic.starts == 2)
    island.send(.stop)
}

@MainActor @Test
func islandTalkKeyStillSendsOneUtteranceWithoutStartingLive() {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    island.send(.beginSpeech)
    #expect(state.listening && island.heldToTalk && !state.live)
    mic.emit()
    island.send(.endSpeech)
    #expect(!state.live && !state.listening && mic.starts == 1 && mic.stops == 1)
    #expect(island.phase == .processing)
    state.doubaoLive = false
    island.send(.tapSpeech)
    #expect(state.listening && !island.heldToTalk && !state.live)
    island.send(.stop)
}

@MainActor @Test func handsFreeDecisionUsesTheLiveMicAndKeepsItOpen() async throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    state.overlay.islandMode = true
    let session = ClientSession(config: SessionConfig(), overlay: state.overlay)
    state.session = session
    state.wire(session)
    session.bindOverlay()
    var replies: [ConfirmReply] = []
    session.connection.sentTap = { event in
        if event.type == EventType.confirmReply, let reply = try? event.payload(ConfirmReply.self) {
            replies.append(reply)
        }
    }
    island.send(.invoke)
    try #require(state.live && mic.starts == 1)
    defer { state.setLive(false) }
    session.handle(Envelope(type: EventType.liveState, ts: 0, data: [
        "on": true, "provider": .string(LiveProviders.doubao),
    ]))
    let model = state.overlay.model
    model.injectedReason = { nil }
    model.clock = { BuddyModel.now - 1 }
    session.handle(Envelope(type: EventType.confirmRequest, ts: 1, data: [
        "confirm_id": "c", "summary": "Send?", "countdown_s": 60, "voice": true,
    ]))
    model.clock = { BuddyModel.now }
    island.refresh()
    let card = try #require(state.pendingDecision)
    #expect(card.voice && card.total == 30 && island.phase == .approval)
    state.approve(card, source: .voice)
    #expect(replies.isEmpty)
    mic.emit(Data(repeating: 32, count: 1920))
    await withCheckedContinuation { c in DispatchQueue.main.async { c.resume() } }
    session.handle(Envelope(type: EventType.liveTranscript, ts: 2, data: [
        "confirm_id": "c", "audio_seq": .number(Double(state.audioSeq)),
        "text": "允许本次", "final": true, "role": "user",
    ]))
    island.refresh()
    #expect(replies == [ConfirmReply(confirmID: "c", approved: true)])
    #expect(state.pendingDecision == nil && island.phase != .approval)
    #expect(state.live && state.liveReady && mic.starts == 1 && mic.stops == 0)
    mic.emit()
    await withCheckedContinuation { c in DispatchQueue.main.async { c.resume() } }
    #expect(session.connection.sentFrames == 2)
}

/// The brain answers starts and stops in order, but the user can toggle
/// Live again before the first run's acknowledgement or stop comes back.
@MainActor @Test(arguments: [false, true])
func doubaoWaitsForThisRunsAcknowledgement(firstReady: Bool) async throws {
    let mic = FakeMic()
    let state = watchState(mic)
    state.provider = "Doubao"
    state.model = BrainLaunch.provider(named: "Doubao").defaultModel
    state.doubaoLive = true
    state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
    let session = try #require(state.session)
    state.wire(session)
    var now: TimeInterval = 0
    state.audioClock = { now }

    func report(_ on: Bool) {
        session.handle(Envelope(type: EventType.liveState, ts: now, data: [
            "on": .bool(on), "provider": .string(LiveProviders.doubao)
        ]))
    }
    func drain() async {
        await withCheckedContinuation { c in DispatchQueue.main.async { c.resume() } }
    }

    state.setLive(true)
    defer { state.setLive(false) }
    try #require(state.live && state.usesDoubaoLive)
    if firstReady { report(true) }
    let oldCallback = mic.onChunk
    mic.emit() // even a queued chunk must not cross the restart
    state.setLive(false)
    state.setLive(true)

    if !firstReady { report(true) } // previous start
    for _ in 0..<13 {
        now += 1
        mic.emit()
        state.checkMicrophoneAudio()
    }
    await drain()
    #expect(state.live && state.overlay.model.state == .listening)
    #expect(session.connection.sentFrames == 0)
    report(false) // previous stop
    #expect(state.live)
    mic.emit() // just before the current start is acknowledged
    report(true)
    oldCallback?(Data([0, 0]))
    await drain()
    #expect(session.connection.sentFrames == 0)
    mic.emit()
    await drain()
    #expect(session.connection.sentFrames == 1)
}

private func deliverWakeFrame(_ client: ClientSession) {
    client.events.frame(CapturedFrame(jpeg: Data(), seq: 1, ts: 1, width: 64, height: 40,
        display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 64, heightPt: 40, scale: 1)))
}

@MainActor @Test
func islandWakeWaitsForConnectionAndFrameOnlyOnce() throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let client = try #require(state.session)
    state.status = .connecting
    state.arkFrameReady = false
    island.invite()
    island.refresh()
    #expect(!state.awaitingLiveStart && mic.starts == 0)
    island.send(.invoke)
    island.send(.invoke)
    #expect(state.awaitingLiveStart && state.canStop && island.phase == .listening)
    client.events.connected(SessionCreated(session: "wake"))
    #expect(state.awaitingLiveStart && mic.starts == 0)
    deliverWakeFrame(client)
    deliverWakeFrame(client)
    #expect(state.live && !state.awaitingLiveStart && mic.starts == 1)
    island.send(.stop)
}

@MainActor @Test(arguments: ["stop", "dismiss", "edit", "configuration", "timeout", "disconnect",
                             "scope", "mode", "approval", "work", "local", "permission"])
func islandWakeRejectsLateFrames(reason: String) throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let client = try #require(state.session)
    var now: TimeInterval = 0
    state.audioClock = { now }
    state.arkFrameReady = false
    island.send(.invoke)
    try #require(state.awaitingLiveStart && mic.starts == 0)
    switch reason {
    case "stop": island.send(.stop)
    case "dismiss": island.send(.dismiss)
    case "edit": island.send(.edit)
    case "mode":
        state.quietSessions = true
        state.mode = state.mode == .guide ? .background : .guide
    case "approval":
        state.overlay.model.requestConfirm(id: "wake", summary: "Confirm", countdown: 5)
        island.send(.invoke)
        state.decline(try #require(state.pendingDecision))
    case "work":
        state.label = .working
        state.label = .idle
    case "configuration":
        state.doubaoLive = false
        state.doubaoLive = true
    case "timeout": now = 60
    case "disconnect":
        state.scheduleReconnect = { _, _ in }
        client.events.disconnected("lost")
        state.status = .connected
    case "scope": client.events.willMoveCapture()
    case "local": state.brainReportsVoiceLocal = true
    default: state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .denied) }
    }
    deliverWakeFrame(client)
    island.refresh()
    #expect(!state.awaitingLiveStart && !state.live && mic.starts == 0)
}

@MainActor @Test
func islandWakeDoesNotTurnDisclosureOrEditingIntoMicPermission() throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let client = try #require(state.session)
    state.consent = Disclosure.Consent(accepted: [])
    island.send(.invoke)
    #expect(state.needsDisclosure && !state.wantsLive && !state.awaitingLiveStart)
    state.needsDisclosure = false
    state.acceptDisclosure()
    island.refresh()
    state.label = .working
    island.send(.invoke)
    state.label = .idle
    island.send(.edit)
    island.send(.invoke)
    #expect(mic.starts == 0 && client.connection.sentEvents == 0)
    state.draft = "保留"
    island.send(.dismiss)
    var sent: [Envelope] = []
    client.connection.sentTap = { sent.append($0) }
    island.send(.invoke)
    #expect(state.draft == "保留" && mic.starts == 1 && state.live && island.phase == .listening)
    #expect(sent.map(\.type) == [EventType.liveStart] && state.pendingText.isEmpty)
    island.send(.stop)
    #expect(state.draft == "保留")
}

@MainActor @Test
func islandWakeColdStartNeverWaitsForKeychainOrResumesAfterStop() throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let client = try #require(state.session)
    state.session = nil
    state.status = .off
    state.arkFrameReady = false
    state.autoStartBrain = true
    state.draft = "未发送"
    var launches = 0
    var checks = 0
    state.ensureBrain = { _, _ in launches += 1 }
    state.keyIsSaved = { _ in checks += 1; return true }
    island.send(.invoke)
    island.send(.invoke)
    #expect(launches == 1 && checks == 0 && state.awaitingLiveStart && mic.starts == 0)
    island.send(.stop)
    state.session = client
    client.events.connected(SessionCreated(session: "after-stop"))
    deliverWakeFrame(client)
    island.refresh()
    #expect(mic.starts == 0 && !state.awaitingLiveStart && state.draft == "未发送")
}

@MainActor @Test
func islandRealtimeWakeRequiresAnExplicitOptInForThatVoiceAndDisclosure() {
    let mic = FakeMic()
    let state = watchState(mic)
    state.onboarded = true
    state.tasks = []
    state.doubaoLive = true
    let island = IslandSession(state: state)
    island.send(.invoke)
    #expect(!state.live && mic.starts == 0)
    state.realtimeOnWake = state.selectedLiveProvider
    state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: false)))
    island.send(.invoke)
    #expect(state.needsDisclosure && !state.wantsLive && !state.awaitingLiveStart)
    #expect(state.shownRecipients == state.recipients(includeLive: true))
    #expect(mic.starts == 0)
    state.needsDisclosure = false
    state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
    island.refresh()
    #expect(mic.starts == 0)
    island.send(.invoke)
    #expect(state.live && mic.starts == 1)
    island.send(.stop)
    state.liveProvider = "openai-realtime:other"
    island.send(.invoke)
    #expect(!state.live && mic.starts == 1 && mic.stops == 1)
}

@MainActor @Test(arguments: [false, true])
func arkVoiceChangesEndLiveUntilExplicitRestart(initiallyOn: Bool) throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let session = try #require(state.session)
    state.voiceOn = initiallyOn
    var sent: [Envelope] = []
    session.connection.sentTap = { sent.append($0) }
    island.send(.invoke)
    defer { state.setLive(false) }
    try #require(state.live && mic.starts == 1)
    #expect(sent.first?.data["speak"]?.bool == initiallyOn)
    state.voiceRate = 0.7
    #expect(state.live && mic.stops == 0)

    state.voiceOn.toggle()
    #expect(!state.live && !state.liveReady && !state.wantsLive)
    #expect(mic.starts == 1 && mic.stops == 1)
    #expect(sent.map(\.type) == [EventType.liveStart, EventType.liveStop])
    #expect(state.overlay.model.bubble?.text == tr("朗读设置已更改，连续语音已关闭。准备好后请重新开启。",
                                                   "Spoken replies changed. Turn Live back on when ready."))
    session.handle(Envelope(type: EventType.liveState, ts: 1, data: [
        "on": .bool(false), "provider": .string(LiveProviders.doubao)
    ]))
    #expect(!state.live && mic.starts == 1)
    state.setLive(true)
    #expect(state.live && mic.starts == 2 && sent.last?.data["speak"]?.bool == !initiallyOn)
}

@MainActor @Test func arkChangingVoiceWhileWaitingCancelsThePendingWake() throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let session = try #require(state.session)
    state.voiceOn = true
    state.arkFrameReady = false
    island.send(.invoke)
    defer { state.setLive(false) }
    try #require(state.awaitingLiveStart && mic.starts == 0)
    state.voiceRate = 0.6
    #expect(state.awaitingLiveStart)
    state.voiceOn = false
    deliverWakeFrame(session)
    #expect(!state.awaitingLiveStart && !state.live && mic.starts == 0)
}

@MainActor @Test func spokenReplyChangesLeaveRealtimeAndPushToTalkAlone() throws {
    let mic = FakeMic()
    let state = watchState(mic)
    state.voiceOn = true
    state.setLive(true)
    try #require(state.live)
    state.voiceOn = false
    #expect(state.live && mic.stops == 0)
    state.setLive(false)

    state.startListening()
    defer { state.stopListening() }
    try #require(state.listening)
    state.voiceOn = true
    #expect(state.listening && mic.starts == 2 && mic.stops == 1)
}

@MainActor @Test func arkPendingDisclosureCannotStartAfterASpeakerChange() {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    state.session = nil
    state.wantsLive = true
    state.voiceRate = 0.6
    #expect(state.wantsLive)
    state.voiceOn.toggle()
    #expect(!state.wantsLive && !state.live && mic.starts == 0)
}

@MainActor @Test(arguments: [false, true])
func automaticVoiceWakeFallsBackToTypingWithoutMicrophone(coldStart: Bool) {
    let mic = FakeMic()
    mic.hasInputDevice = false
    mic.startError = MicStreamer.StartError.noInputDevice
    let island = doubaoIsland(mic)
    let state = island.state
    state.draft = "保留草稿"
    if coldStart {
        state.status = .connecting
        state.arkFrameReady = false
    }
    island.send(.invoke)
    #expect(island.phase == .typing)
    #expect(!state.live && !state.awaitingLiveStart && !state.answerIsProblem)
    #expect(state.overlay.model.state != .error)
    #expect(mic.starts == 0)
    #expect(state.draft == "保留草稿")
}

@MainActor @Test(arguments: [false, true])
func automaticVoiceWakeFallsBackToTypingWhenMicrophoneDisappearsAtStart(deferred: Bool) throws {
    let mic = FakeMic()
    mic.hasInputDevice = true
    mic.startError = MicStreamer.StartError.noInputDevice
    let island = doubaoIsland(mic)
    let state = island.state
    let client = try #require(state.session)
    var now: TimeInterval = 0
    state.audioClock = { now }
    if deferred {
        state.arkFrameReady = false
        island.send(.invoke)
        try #require(state.awaitingLiveStart && mic.starts == 0)
        deliverWakeFrame(client)
    } else {
        island.send(.invoke)
    }
    #expect(island.phase == .typing)
    #expect(!state.live && !state.awaitingLiveStart && !state.answerIsProblem)
    #expect(state.overlay.model.state != .error)
    #expect(mic.starts == 1)
    now += 5
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.state != .error)
}

@MainActor @Test(arguments: [false, true])
func explicitSpeechActionsReportMissingMicrophoneAndKeepKeyboardAvailable(useLive: Bool) {
    let mic = FakeMic()
    mic.hasInputDevice = false
    mic.startError = MicStreamer.StartError.noInputDevice
    let island = doubaoIsland(mic)
    let state = island.state
    var now: TimeInterval = 0
    state.audioClock = { now }
    if useLive {
        island.toggleLive()
    } else {
        island.send(.beginSpeech)
    }
    let expected = tr("未检测到麦克风，可直接打字。", "No microphone found. Type instead.")
    #expect(island.phase == .problem)
    #expect(!state.live && !state.listening)
    #expect(state.overlay.model.state == .error)
    #expect(state.overlay.model.labelText == expected)
    now += 5
    state.checkMicrophoneAudio()
    #expect(state.overlay.model.labelText == expected)
    island.send(.edit)
    #expect(island.phase == .typing)
}

@MainActor @Test
func seedRealtimeNameInPlannerFieldExplainsTheMismatchBeforeRecording() {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    state.keyIsSaved = { _ in true }
    for name in ["SeedRealtime", " seed-realtime ", LiveProviders.seedRealtime] {
        state.model = name
        island.send(.tapSpeech)
        #expect(mic.starts == 0 && !state.listening && !state.live)
        #expect(state.answerIsProblem && state.answer?.contains("Seed-Realtime") == true)
        #expect(state.seedPlannerIssue != nil)
        if state.listening { state.discardListening() }
    }
    state.model = "ep-custom"
    #expect(state.seedPlannerIssue == nil)
    #expect(!state.seedRealtime && state.usesDoubaoLive)
    state.model = "SeedRealtime"
    let consent = state.consent
    var configured: [String] = []
    state.applyBrainSettings = { [weak state] in configured = state?.keyAccountsForBrain ?? [] }
    state.restoreSeedPlannerForLive()
    #expect(state.providerSpec == LiveProviders.doubao && state.selectedLiveProvider == LiveProviders.seedRealtime)
    #expect(configured == [Doubao.key, Doubao.realtimeKey, BrainLaunch.jevKey])
    #expect(state.consent == consent && !state.live && mic.starts == 0)
    state.session?.events.connected(SessionCreated(session: "restored", provider: LiveProviders.doubao,
                                                   decider: "local", stt: LiveProviders.doubao, voice_local: false))
    island.send(.invoke)
    #expect(state.needsDisclosure && !state.disclosureAccepted && mic.starts == 0)
}

@MainActor @Test
func seedRealtimeChecksItsOwnKeyBeforeOpeningTheMic() throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let client = try #require(state.session)
    state.seedRealtime = true
    state.brainIsRunning = { true }
    state.keyIsSaved = { $0 == Doubao.key }
    state.consent.accept(state.recipients(includeLive: true))
    client.events.connected(SessionCreated(session: "seed", provider: LiveProviders.doubao,
                                           decider: "local", stt: LiveProviders.doubao, voice_local: false))
    island.send(.invoke)
    defer { state.setLive(false) }
    #expect(!state.live && mic.starts == 0)
    #expect(state.answerIsProblem && state.answer?.contains("Seed-Realtime") == true)
    #expect(state.missingSeedVoiceKey && state.seedPlannerIssue == nil)
    state.keyIsSaved = { $0 == Doubao.key || $0 == Doubao.realtimeKey }
    #expect(!state.missingSeedVoiceKey)
    island.send(.invoke)
    #expect(state.live && !state.listening && mic.starts == 1)
}

@MainActor @Test func jevGroundingIsDisclosedOnlyWithItsSavedKeyAndSeed() {
    let state = doubaoIsland(FakeMic()).state
    state.keyIsSaved = { _ in true }
    #expect(!state.keyAccountsForBrain.contains(BrainLaunch.jevKey))
    state.seedRealtime = true
    #expect(state.keyAccountsForBrain.contains(BrainLaunch.jevKey))
    #expect(state.recipients(includeLive: true).contains("TypeSafe"))
    #expect(!state.recipients(includeLive: false).contains("TypeSafe"))
    #expect(state.seedRealtimeNote.contains("TypeSafe"))
}

@MainActor @Test
func seedRealtimeNeedsSeparateConsentAndMatchingState() async throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let client = try #require(state.session)
    state.seedRealtime = true
    state.showDisclosure = {}
    state.keyIsSaved = { $0 != BrainLaunch.jevKey }
    #expect(state.keyAccountsForBrain == ["ARK_API_KEY", "SEED_REALTIME_API_KEY"])
    #expect(state.doubaoLiveRefusal != nil) // unknown planner
    client.events.connected(SessionCreated(session: "seed", provider: LiveProviders.doubao,
                                           decider: "local", stt: "off", voice_local: false))
    var sent: [Envelope] = []
    client.connection.sentTap = { sent.append($0) }
    island.send(.invoke)
    #expect(state.needsDisclosure && !state.disclosureAccepted && mic.starts == 0)
    #expect(state.shownRecipients == ["Volcengine Ark (Doubao)", "Doubao Voice (Seed-Realtime)"])
    #expect(state.disclosureText.contains(state.seedRealtimeNote))
    state.consent.accept(state.shownRecipients)
    state.needsDisclosure = false
    island.send(.invoke)
    defer { state.setLive(false) }
    try #require(state.live && mic.starts == 1)
    #expect(sent.first?.data["provider"]?.string == "seed-realtime:1.3.0.0")
    func ready(_ provider: String) {
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: ["on": true, "provider": .string(provider)]))
    }
    func drain() async {
        await withCheckedContinuation { c in DispatchQueue.main.async { c.resume() } }
    }
    ready(LiveProviders.doubao)
    #expect(!state.liveReady)
    mic.emit()
    ready(LiveProviders.seedRealtime)
    await drain()
    #expect(state.liveReady && client.connection.sentFrames == 0)
    state.label = .thinking
    island.refresh()
    #expect(island.phase == .processing)
    client.handle(Envelope(type: EventType.liveActivity, ts: 2, data: ["who": "agent", "active": true]))
    mic.emit()
    await drain()
    #expect(state.live && state.liveReady && client.connection.sentFrames == 1 && mic.stops == 0)
    client.handle(Envelope(type: EventType.liveTranscript, ts: 2, data: ["role": "agent", "text": "先打开", "final": false]))
    #expect(state.answer == "先打开")
    client.handle(Envelope(type: EventType.liveActivity, ts: 3, data: ["who": "agent", "active": false, "interrupted": true]))
    #expect(state.answer == nil)
    client.handle(Envelope(type: EventType.liveTranscript, ts: 3, data: ["role": "agent", "text": "旧回复", "final": true]))
    #expect(state.answer == nil)
    client.handle(Envelope(type: EventType.liveActivity, ts: 4, data: ["who": "agent", "active": true]))
    client.handle(Envelope(type: EventType.liveTranscript, ts: 4, data: ["role": "agent", "text": "已停下", "final": true]))
    #expect(state.answer == "已停下")
    mic.emit()
    mic.emit()
    await drain()
    #expect(client.connection.sentFrames == 3)
    mic.emit()
    state.seedRealtime = false
    await drain()
    #expect(!state.live && mic.stops == 1 && client.connection.sentFrames == 3)
    #expect(sent.last?.type == EventType.liveStop)
    #expect(state.keyAccountsForBrain == ["ARK_API_KEY"])
}
