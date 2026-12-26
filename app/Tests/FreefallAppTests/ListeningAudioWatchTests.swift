import AppKit
import Foundation
import SwiftUI
@testable import FreefallClient
@testable import FreefallCore
import Testing
@testable import FreefallApp

private final class SilentVoiceOutput: LiveVoiceOutput {
    func play(_ pcm: Data) {}
    func flush() {}
}

private struct MicFailure: Error {}

private final class FakeMic: MicrophoneStreaming {
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var onFailure: ((Error) -> Void)?
    var lastFailure: Error?
    var deviceID: UInt32?
    var hasInputDevice = true
    var startError: Error?
    var onStopHook: (() -> Void)?
    private(set) var starts = 0
    private(set) var stops = 0

    func start() throws {
        starts += 1
        lastFailure = nil
        if let startError { throw startError }
    }

    func stop() {
        stops += 1
        onStopHook?()
    }

    func emit(_ data: Data = Data([0, 0])) { onChunk?(data) }
    func fail(_ error: Error) {
        lastFailure = error
        onFailure?(error)
    }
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
    s.session?.connection.mediaTap = { _ in }
    s.session?.voice = SilentVoiceOutput()
    s.status = .connected
    return s
}

@MainActor @Test func liveUnconfirmedStepDoesNotReplaceTheReplyOrFollowAnotherSession() throws {
    let state = watchState(FakeMic())
    state.tasks = []  // AppState restores history, including tasks recorded by earlier tests.
    let s = try #require(state.session)
    state.wire(s)
    state.live = true
    state.liveDetail = "Example · 1 fps"
    state.showAnswer("Existing answer")

    func prompt(_ id: String) {
        s.events.confirmationShown(ConfirmRequest(confirmID: id, cmdID: "c1", summary: "Private sample", countdown: 3))
    }
    prompt("old")
    prompt("new")
    s.events.confirmationAnswered("old", false)
    #expect(state.liveConfirmationNote == nil)
    s.events.confirmationAnswered("new", false)
    #expect(state.liveConfirmationNote == tr("上一步未获确认", "Step not confirmed"))
    #expect(state.answer == "Existing answer" && !state.answerIsProblem)
    #expect(state.liveDetail == "Example · 1 fps" && state.tasks.isEmpty)
    state.label = .waiting
    #expect(state.liveConfirmationNote == nil)
    state.label = .listening
    #expect(state.liveConfirmationNote != nil)
    prompt("next")
    #expect(state.liveConfirmationNote == nil)
    s.events.confirmationAnswered("next", true)
    s.events.confirmationAnswered("new", false)
    #expect(state.liveConfirmationNote == nil)

    prompt("gone")
    let replacement = ClientSession(config: SessionConfig())
    state.session = replacement
    state.wire(replacement)
    s.events.confirmationAnswered("gone", false)
    #expect(state.liveConfirmationNote == nil)
}

@MainActor @Test func liveUnconfirmedStepOnlyLastsForTheCurrentVoiceTurn() throws {
    let state = watchState(FakeMic())
    let s = try #require(state.session)
    state.wire(s)
    func miss() {
        s.events.confirmationShown(ConfirmRequest(confirmID: "p", cmdID: "c1", summary: "Example", countdown: 3))
        s.events.confirmationAnswered("p", false)
    }
    miss()
    #expect(state.liveConfirmationNote == nil)
    state.live = true
    miss()
    #expect(state.liveConfirmationNote != nil)
    let activity = try JSONDecoder().decode(LiveActivity.self, from: Data(#"{"who":"user","active":true}"#.utf8))
    s.events.liveActivity(activity)
    #expect(state.liveConfirmationNote == nil)
    miss()
    state.endLive(notify: false)
    state.live = true
    #expect(state.liveConfirmationNote == nil)
    state.showProblem("Existing problem")
    miss()
    #expect(state.liveConfirmationNote == nil && state.answer == "Existing problem")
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

@MainActor @Test(arguments: [false, true])
func endingPushToTalkResetsOnlyItsMeter(discard: Bool) async {
    let mic = FakeMic()
    let state = watchState(mic)
    let model = state.overlay.model
    let client = state.session
    state.startListening()
    let oldLevel = mic.onLevel
    oldLevel?(0.35)
    await withCheckedContinuation { c in DispatchQueue.main.async { c.resume() } }
    #expect(model.rawLevel == 0.35)

    state.session = nil  // End without sampling the pointer for an audio commit.
    if discard { state.discardListening() } else { state.stopListening() }
    #expect(!state.listening && mic.stops == 1 && state.micBars == nil && model.rawLevel == 0)

    state.session = client
    state.startListening()
    mic.onLevel?(0.6)
    oldLevel?(0.95)
    await withCheckedContinuation { c in DispatchQueue.main.async { c.resume() } }
    #expect(state.listening && model.rawLevel == 0.6)
    state.session = nil
    state.discardListening()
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

@MainActor @Test(arguments: [false, true])
func userTranscriptNeverDisplaysOnOverlay(stopLocally: Bool) {
    let mic = FakeMic()
    let state = watchState(mic)
    let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
    state.session = client
    state.wire(client)
    state.live = true
    client.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": true]))
    client.handle(Envelope(type: EventType.liveTranscript, ts: 1, data: ["role": "user", "text": "123", "final": true]))
    #expect(state.overlay.model.bubble == nil)
    if stopLocally {
        state.endLive(notify: false)
        client.handle(Envelope(type: EventType.liveTranscript, ts: 2, data: ["role": "user", "text": "456"]))
    }
    client.handle(Envelope(type: EventType.liveState, ts: 3, data: ["on": false]))
    #expect(state.overlay.model.bubble == nil)
    #expect(!state.live && mic.stops == 1)
}

@MainActor @Test func endingLivePreservesAgentReplyBubble() throws {
    let state = watchState(FakeMic())
    let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
    state.session = client
    state.wire(client)
    state.live = true
    client.handle(Envelope(type: EventType.liveTranscript, ts: 0, data: ["role": "user", "text": "123"]))
    #expect(state.overlay.model.bubble == nil)
    client.handle(Envelope(type: EventType.liveTranscript, ts: 1, data: ["role": "agent", "text": "456"]))
    let replacement = try #require(state.overlay.model.bubble)
    #expect(replacement.style == .say && replacement.text == "456")
    client.handle(Envelope(type: EventType.liveState, ts: 2, data: ["on": false]))
    #expect(state.overlay.model.bubble == replacement)
}

@MainActor @Test(arguments: [false, true])
func lateLiveUserTranscriptLeavesAgentReplyAlone(retired: Bool) throws {
    let app = watchState(FakeMic())
    let old = ClientSession(config: SessionConfig(), overlay: app.overlay)
    app.session = old
    app.wire(old)
    app.live = true
    app.endLive(notify: false)
    if retired {
        let current = ClientSession(config: SessionConfig(), overlay: app.overlay)
        app.session = current
        app.wire(current)
        app.live = true
    }
    app.overlay.model.say("answer")
    let before = try #require(app.overlay.model.bubble)
    old.handle(Envelope(type: EventType.liveTranscript, ts: 1, data: ["role": "user", "text": "123"]))
    #expect(app.overlay.model.bubble == before)
}

@MainActor @Test func liveUserTranscriptForwardsToObserversWithoutShowingBubble() {
    let mic = FakeMic()
    let app = watchState(mic)
    let client = ClientSession(config: SessionConfig(), overlay: app.overlay)
    app.session = client
    app.wire(client)
    app.live = true
    let model = app.overlay.model
    var seen: [String] = []
    let forward = client.events.liveTranscript
    defer { client.events.liveTranscript = forward }
    client.events.liveTranscript = { line in
        seen.append(line.text)
        forward(line)
        app.endLive(notify: false)
    }
    client.handle(Envelope(type: EventType.liveTranscript, ts: 1, data: ["role": "user", "text": "123"]))
    #expect(seen == ["123"])
    #expect(model.bubble == nil)
    #expect(!app.live && mic.stops == 1)
}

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

    state.mode = state.mode == .drive ? .background : .drive  // closes the session and reconnects; the brain fails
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
    #expect(state.live && state.liveReady && mic.stops == 0)
    #expect(sent.last?.type == EventType.inputNack)
    island.toggleLive()
    mic.emit()
    await drain()
    #expect(!state.live && !state.liveReady && mic.stops == 1)
    #expect(client.connection.sentFrames == 2)
    #expect(sent.last?.type == EventType.liveStop)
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
    island.toggleLive()
    state.label = .paused
    island.refresh()
    #expect(!state.live && mic.stops == 1 && mic.starts == 1)
    island.toggleLive()
    #expect(state.live && mic.starts == 2)
    island.toggleLive()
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
    session.connection.mediaTap = { _ in }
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

@MainActor @Test(arguments: [false, true])
func qwenDirectKeepsOpeningAudioOutOfPushToTalk(stopped: Bool) async throws {
    let mic = FakeMic()
    let state = watchState(mic)
    state.liveProvider = LiveProviders.qwenDirect
    state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
    let client = try #require(state.session)
    state.wire(client)
    func report(_ on: Bool) {
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "provider": .string(LiveProviders.qwenDirect), "on": .bool(on),
        ]))
    }
    func drain() async {
        await withCheckedContinuation { c in DispatchQueue.main.async { c.resume() } }
    }

    state.setLive(true)
    defer { state.setLive(false) }
    try #require(state.live && !state.liveReady)
    let first = try #require(mic.onChunk)
    first(Data([2, 3]))
    await drain()
    #expect(client.connection.sentFrames == 0)
    if stopped { state.setLive(false) }
    report(false)
    try #require(!state.live && mic.stops == 1)
    #expect(client.connection.sentFrames == 0)

    state.setLive(true)
    first(Data([4, 5]))  // A late callback from the first capture.
    report(true)
    await drain()
    #expect(state.liveReady && client.connection.sentFrames == 0)
    state.setLive(false)
    report(false)

    state.setLive(true)
    mic.emit()
    await drain()
    #expect(client.connection.sentFrames == 0)
    report(true)
    #expect(state.liveReady && client.connection.sentFrames == 1)
    mic.emit()
    await drain()
    #expect(client.connection.sentFrames == 2)
}

@MainActor @Test(arguments: [false, true])
func qwenDirectRebindsTheOpenMicOnReconnect(firstReady: Bool) async throws {
    let mic = FakeMic()
    let state = watchState(mic)
    state.liveProvider = LiveProviders.qwenDirect
    state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
    let first = try #require(state.session)
    state.wire(first)
    state.setLive(true)
    defer { state.setLive(false) }
    try #require(state.live)
    let ready = Envelope(type: EventType.liveState, ts: 1, data: [
        "provider": .string(LiveProviders.qwenDirect), "on": true,
    ])
    if firstReady { first.handle(ready) }
    mic.emit()
    let before = first.connection.sentFrames

    // Changing the shared screen in a local session reconnects with the same mic.
    state.liveReady = false
    state.session = nil
    let next = ClientSession(config: SessionConfig())
    next.connection.mediaTap = { _ in }
    state.session = next
    state.wire(next)
    next.startLive(provider: state.selectedLiveProvider)
    first.handle(ready)
    next.handle(ready)
    #expect(next.connection.sentFrames == 0)
    mic.emit()
    #expect(first.connection.sentFrames == before)
    #expect(next.connection.sentFrames == 1 && mic.starts == 1)
}

@MainActor
private final class TestRunCapture: TestCaptureSource {
    var starts = 0
    var stops = 0
    var pauses = 0
    var scopes = 0
    var recordingConfig: SessionConfig?
    var archive: LocalTestArchive?
    func start(config: SessionConfig, deviceID: UInt32?) async throws {
        recordingConfig = config
        #expect(config.captureEnabled && config.ownerToken == nil)
        starts += 1
        archive?.recordAudio(Data(repeating: 35, count: 1920))
    }
    func changeScope(_ config: SessionConfig) async { recordingConfig = config; scopes += 1 }
    func pauseFrames() { pauses += 1 }
    func stop() { stops += 1 }
}

@MainActor @Test
func manualRecordingTracksScopeAndStopsBothInputs() async throws {
    enum Change: CaseIterable { case disconnected, recipients, account, service, address, ordinaryStop, queueFull }
    for change in Change.allCases {
        let mic = FakeMic()
        let source = TestRunCapture()
        let state = watchState(mic)
        let root = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        state.session = nil
        state.onboarded = true
        state.quietSessions = true
        state.tasks = []
        state.autoStartBrain = true
        state.sharedDisplayID = 7
        state.letModelSeeFreefall = true
        state.liveProvider = LiveProviders.qwenDirect
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        state.testRoot = root
        state.makeTestCapture = { archive, _ in source.archive = archive; return source }
        var config = SessionConfig()
        config.ownerToken = "synthetic-owner"
        config.captureEnabled = false
        config.inputTap = false
        let client = ClientSession(config: config)
        client.voice = SilentVoiceOutput()
        client.opened()
        client.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: [
            "session": "local", "owner_proof": .string(try #require(client.expectedBrainProof)),
        ]))
        state.session = client
        state.wire(client)
        defer { state.setLive(false); client.close() }
        if change == .ordinaryStop {
            state.installingUpdate = { true }
            state.recordSkydive()
            #expect(state.testRun == nil)
            state.installingUpdate = { false }
        }
        state.recordSkydive()
        let run = try #require(state.testRun)
        await run.preparation?.value
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.qwenDirect),
            "replay_id": .string("ep-20261223T043615Z-0123456789abcdef0123456789abcdef"),
        ]))
        try #require(state.live && mic.starts == 1)
        switch change {
        case .disconnected:
            state.session = nil
            state.letModelSeeFreefall = false
            #expect(source.pauses == 1)
            await withCheckedContinuation { c in DispatchQueue.main.async { c.resume() } }
            #expect(source.recordingConfig?.capture.includeOwnWindows == false)
        case .recipients:
            let created = try JSONDecoder().decode(SessionCreated.self, from:
                Data(#"{"session":"s2","provider":"anthropic:claude-sonnet-4-6"}"#.utf8))
            client.events.connected(created)
            #expect(!state.disclosureAccepted && source.pauses == 1)
        case .account:
            let selected = state.provider
            let model = state.model
            var applied = 0
            state.applyBrainSettings = { applied += 1 }
            state.chooseModel(RaixisAccount.providerName)
            #expect(state.model == model && applied == 0)
            state.provider = RaixisAccount.providerName
            #expect(state.provider == selected && state.canAccessSkydiveReplay)
        case .service: state.autoStartBrain = false
        case .address: state.brainURL = "ws://example.invalid/v1/session"
        case .ordinaryStop: break
        case .queueFull:
            run.archive.recordAudio(Data(count: 33 * 1024 * 1024))
            _ = try? await run.archive.finish()
            await withCheckedContinuation { c in DispatchQueue.main.async { c.resume() } }
            await state.testSave?.value
            #expect(state.testRun == nil && state.testIssue == "本机录制写入队列已满")
            continue
        }
        #expect(state.testRun === run && source.stops == 0)
        var restartCount = 0
        state.performRelaunch { restartCount += 1 }
        #expect(restartCount == 0)
        state.stopTestRecording()
        if change == .ordinaryStop {
            #expect(state.testSave != nil)
            #expect(UpdateController(state: state).taskRunning)
            state.performRelaunch { restartCount += 1 }
            #expect(restartCount == 0)
        }
        await state.testSave?.value
        state.performRelaunch { restartCount += 1 }
        #expect(restartCount == 1)
        #expect(!state.live && mic.stops > 0 && source.stops == 1)
        if change == .account {
            state.provider = RaixisAccount.providerName
            #expect(state.usesRaixis)
        }
        if change == .ordinaryStop {
            let events = try String(contentsOf: run.archive.directory.appending(path: "part-0001.js"), encoding: .utf8)
            #expect(!events.contains("本机继续录制"))
        }
    }
}

@MainActor @Test
func localRecordingUsesTheAlreadySharedDisplayAcrossReconnects() async throws {
    let state = watchState(FakeMic())
    state.quietSessions = true
    state.onboarded = true
    state.autoStartBrain = true
    state.tasks = []
    state.liveProvider = LiveProviders.qwenDirect
    state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
    let root = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
    defer { try? FileManager.default.removeItem(at: root) }
    let source = TestRunCapture()
    state.testRoot = root
    state.makeTestCapture = { archive, _ in source.archive = archive; return source }
    var config = SessionConfig()
    config.captureMode = .screen
    let session = ClientSession(config: config)
    defer { session.close() }
    state.session = session
    let original = session.configCapture { 7 }
    session.capturer = ScreenCapturer(options: original, clock: session.clock) { _ in }
    #expect(state.sharedDisplayID == nil)
    state.recordSkydive()
    let run = try #require(state.testRun)
    state.pauseListening()
    await run.preparation?.value
    let recording = try #require(source.recordingConfig)
    #expect(recording.sharedDisplayID == 7)
    state.session = nil
    var next = SessionConfig()
    state.configureShare(&next)
    let client = ClientSession(config: next)
    defer { client.close() }
    #expect(client.configCapture { 8 }.displayID == 7)
    state.stopTestRecording()
    await state.testSave?.value
    state.configureShare(&next)
    #expect(next.sharedDisplayID == nil)
}

@MainActor @Test
func skydiveReplaySurvivesListeningUntilManualStop() async throws {
    let mic = FakeMic()
    let state = watchState(mic)
    let root = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)
    defer { try? FileManager.default.removeItem(at: root) }
    let source = TestRunCapture()
    state.testRoot = root
    state.makeTestCapture = { archive, _ in source.archive = archive; return source }
    state.tasks = []
    state.liveProvider = LiveProviders.qwenDirect
    state.onboarded = true
    state.autoStartBrain = true
    state.consent = Disclosure.Consent(accepted: [])
    let old = try #require(state.session)
    state.wire(old)
    var cfg = SessionConfig()
    cfg.ownerToken = "local-fixture"
    cfg.captureEnabled = false
    cfg.inputTap = false
    let client = ClientSession(config: cfg)
    client.voice = SilentVoiceOutput()
    client.opened()
    let proof = try #require(client.expectedBrainProof)
    client.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: [
        "session": "fixture", "owner_proof": .string(proof),
    ]))
    state.session = client
    state.wire(client)
    defer { state.setLive(false); client.close() }
    var starts: [Envelope] = []
    client.connection.sentTap = { if $0.type == EventType.liveStart { starts.append($0) } }
    state.recordSkydive()
    try #require(state.reviewingReplay && !state.live && mic.starts == 0)
    state.acceptDisclosure()
    #expect(source.starts == 0 && !FileManager.default.fileExists(atPath: root.path))
    state.finishReplayDisclosure()
    let run = try #require(state.testRun)
    await run.preparation?.value
    #expect(source.starts == 1)
    let start = try #require(starts.first)
    #expect(try start.payload(LiveStart.self).record_replay == true)
    let id = "ep-20261223T043615Z-0123456789abcdef0123456789abcdef"
    let provider = JSONValue.string(LiveProviders.qwenDirect)
    let on = Envelope(type: EventType.liveState, ts: 1, data: [
        "on": true, "provider": provider, "replay_id": .string(id),
    ])
    old.handle(on)
    #expect(state.replay == .requested)
    client.handle(on)
    let episode = try #require(SkydiveReplay.Episode(id))
    #expect(state.replay == .recording(episode))
    state.pauseListening()
    #expect(state.replay == .closing(episode))
    client.handle(Envelope(type: EventType.liveState, ts: 2, data: ["on": false, "provider": provider]))
    #expect(state.replay == .ready(episode))
    #expect(state.testRun === run && source.stops == 0 && !state.live)
    source.archive?.recordAudio(Data(repeating: 65, count: 1920))
    state.setLive(true)
    try #require(starts.count == 2)
    #expect(try starts[1].payload(LiveStart.self).record_replay == true)
    let second = "ep-20261223T043617Z-1123456789abcdef0123456789abcdef"
    client.handle(Envelope(type: EventType.liveState, ts: 3, data: [
        "on": true, "provider": provider, "replay_id": .string(second),
    ]))
    #expect(state.testRun === run && source.starts == 1)
    state.stopTestRecording()
    state.stopTestRecording()
    await state.testSave?.value
    #expect(source.stops == 1 && !state.live && state.testRun == nil)
    let index = try #require(state.savedTest)
    #expect(state.replay.destination(folder: false, root: root, saved: index) == index)
    let part = try String(contentsOf: run.archive.directory.appending(path: "part-0001.js"), encoding: .utf8)
    #expect(part.contains(id) && part.contains(second) && part.contains("stop"))
    let wav = try Data(contentsOf: run.archive.directory.appending(path: "part-0001.wav"))
    #expect(wav.range(of: Data(repeating: 65, count: 1920)) != nil)
    client.handle(Envelope(type: EventType.liveState, ts: 4, data: ["on": false, "provider": provider]))
    state.setLive(true)
    try #require(starts.count == 3)
    #expect(try starts[2].payload(LiveStart.self).record_replay == nil)
    #expect(state.testRun == nil && source.starts == 1)
}

@MainActor @Test
func skydiveStartsFromDoubaoOnlyAfterItsOwnDisclosure() throws {
    let mic = FakeMic()
    let state = watchState(mic)
    state.provider = Doubao.name
    state.model = Doubao.model
    state.doubaoLive = true
    state.seedRealtime = true
    state.keyIsSaved = { $0 == Bailian.key }
    state.onboarded = true
    state.applyBrainSettings = {}
    state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
    let session = try #require(state.session)
    state.wire(session)
    SettingsView(state: state).liveEnginePicker.selection = LiveProviders.qwenDirect
    try #require(!state.automaticIslandVoice && !state.live && mic.starts == 0)
    var disclosures = 0
    state.showDisclosure = { disclosures += 1 }
    state.setLive(true)
    #expect(disclosures == 1 && state.wantsLive && state.shownRecipients.contains("Alibaba Cloud"))
    try #require(!state.live && mic.starts == 0)
    state.acceptDisclosure()
    defer { state.setLive(false) }
    try #require(state.live && !state.liveReady && mic.starts == 1)
    func connected(_ provider: String) {
        session.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "provider": .string(provider), "on": .bool(true),
        ]))
    }
    connected(LiveProviders.seedRealtime)
    #expect(!state.liveReady)
    connected(LiveProviders.qwenDirect)
    #expect(state.liveReady && state.liveDetail == tr("千问实时语音", "Qwen Live"))
    state.setLive(false)
    #expect(!state.live && !state.liveReady && mic.stops == 1)
}

@MainActor @Test(arguments: [Doubao.name, Bailian.name])
func skydiveAccessibilityNoticeFollowsCurrentCapture(provider: String) throws {
    let state = watchState(FakeMic())
    state.provider = provider
    state.applyBrainSettings = {}
    SettingsView(state: state).liveEnginePicker.selection = LiveProviders.qwenDirect
    let old = try #require(state.session)
    state.wire(old)
    let client = ClientSession(config: SessionConfig())
    state.session = client
    state.wire(client)
    let blocked = ErrorEvent(code: "accessibility", message: ScreenCapturer.needsAccessibility)
    client.events.error(blocked)
    #expect(state.answerIsProblem && state.problemSettingsPane == .privacy)
    #expect(state.problemDescription?.contains(ControlPermission.displayName()) == true)
    #expect(state.problemDescription?.contains(tr("密码", "password")) == true)
    // A successful preflight, a retired session, and a blank frame do not prove recovery.
    #expect(state.currentPermissions().accessibility)
    old.noteScreenFrame()
    deliverWakeFrame(old)
    deliverWakeFrame(client)
    #expect(state.answerIsProblem && state.answer != nil)
    client.noteScreenFrame()
    deliverWakeFrame(client)
    #expect(!state.answerIsProblem && state.answer == nil && state.problemPane == nil)
    #expect(state.barDetail != blocked.message)
    client.events.error(blocked)
    state.showProblem("another problem", pane: .voice)
    client.noteScreenFrame()
    deliverWakeFrame(client)
    #expect(state.answer == "another problem" && state.problemSettingsPane == .voice)
}

@MainActor @Test(arguments: [false, true])
func changingDesktopProviderCannotTransferSkydiveMic(fromArk: Bool) throws {
    let mic = FakeMic()
    let state = watchState(mic)
    state.provider = fromArk ? Doubao.name : "Local"
    if fromArk { state.skydiveForArk = true } else { state.liveProvider = LiveProviders.qwenDirect }
    state.model = fromArk ? Doubao.model : "qwen3-vl:4b-instruct"
    state.applyBrainSettings = {}
    state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
    let client = try #require(state.session)
    state.wire(client)
    let source = state.selectedLiveProvider
    state.setLive(true)
    defer { state.setLive(false) }
    client.handle(Envelope(type: EventType.liveState, ts: 1, data: ["provider": .string(source), "on": true]))
    try #require(state.liveReady && state.live && mic.starts == 1)
    state.chooseModel(state.provider)
    #expect(state.liveReady && state.live && mic.stops == 0)
    state.chooseModel(fromArk ? "Local" : Doubao.name)
    #expect(state.selectedLiveProvider != source)
    #expect(!state.live && !state.liveReady && mic.stops == 1)
    client.handle(Envelope(type: EventType.liveState, ts: 2, data: ["provider": .string(source), "on": true]))
    #expect(!state.live && !state.liveReady && mic.starts == 1)
}

@MainActor @Test(arguments: [false, true])
func aPendingSkydiveStartBelongsToTheSelectedEngine(changeProvider: Bool) throws {
    let mic = FakeMic()
    let state = watchState(mic)
    state.provider = changeProvider ? Doubao.name : "Local"
    state.applyBrainSettings = {}
    state.showDisclosure = {}
    state.ensureBrain = { _, _ in }
    state.consent = Disclosure.Consent(accepted: [])
    let picker = SettingsView(state: state).liveEnginePicker
    picker.selection = LiveProviders.qwenDirect
    state.setLive(true)
    defer { state.setLive(false) }
    try #require(state.wantsLive && !state.live && mic.starts == 0)
    if changeProvider { state.chooseModel(Bailian.name) }
    else { picker.selection = LiveProviders.appDefault }
    #expect(!state.wantsLive)
    state.acceptDisclosure()
    #expect(!state.live && mic.starts == 0)
}

@MainActor @Test(arguments: [false, true])
func switchingQwenDirectDoesNotTransferAnOpenMic(fromDirect: Bool) throws {
    let mic = FakeMic()
    let state = watchState(mic)
    state.liveProvider = fromDirect ? LiveProviders.qwenDirect : LiveProviders.appDefault
    state.realtimeOnWake = state.selectedLiveProvider
    state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
    state.brainIsRunning = { false }
    let client = try #require(state.session)
    state.wire(client)
    state.setLive(true)
    defer { state.setLive(false) }
    try #require(state.live && mic.starts == 1)
    state.session = nil
    SettingsView(state: state).liveEnginePicker.selection = fromDirect ? LiveProviders.appDefault : LiveProviders.qwenDirect
    #expect(!state.live && mic.stops == 1)
    #expect(state.realtimeOnWake == state.selectedLiveProvider)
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
func queuedTextStartsReplyWaitAfterTheFirstFrameOnly() throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let client = try #require(state.session)
    var submitted = 0
    var timers: [DispatchWorkItem] = []
    island.scheduleReplyTimeout = { timers.append($0) }
    client.connection.sentTap = { if $0.type == EventType.inputTextAppend { submitted += 1 } }

    state.arkFrameReady = false
    state.draft = "synthetic"
    island.submit()
    #expect(island.phase == .processing && island.signal == .waiting)
    #expect(submitted == 0 && timers.isEmpty)
    #expect(island.textWaitLabel == tr("等待画面", "Waiting for the screen"))
    deliverWakeFrame(client)
    deliverWakeFrame(client)
    island.refresh()
    #expect(submitted == 1 && timers.count == 1 && mic.starts == 0)
    #expect(island.textWaitLabel == tr("等待回复", "Waiting for a reply"))
    #expect(island.phase == .processing && island.signal == .thinking)

    let timeout = try #require(timers.first)
    timeout.perform()
    #expect(island.phase == .problem && !state.answerIsProblem && state.answer == nil)
    client.events.label(LabelUpdated(label: "Thinking"))
    island.refresh()
    #expect(island.phase == .processing && island.textWaitLabel == nil)
    client.events.label(LabelUpdated(label: "Listening"))
    state.showAnswer("ready")
    island.refresh()
    #expect(island.phase == .reply && island.content == .text("ready"))
    #expect(submitted == 1 && timers.count == 1)
}

@MainActor @Test
func sameTextFromTwoIslandsHasOneCurrentReplyTimer() throws {
    let first = doubaoIsland(FakeMic())
    let state = first.state
    let second = IslandSession(state: state)
    var timers: [DispatchWorkItem] = []
    first.scheduleReplyTimeout = { timers.append($0) }
    second.scheduleReplyTimeout = first.scheduleReplyTimeout
    state.live = true
    state.liveReady = true
    state.draft = "same"
    first.submit()
    #expect(first.phase == .processing && state.live)
    state.draft = "same"
    second.submit()
    first.refresh()
    try #require(timers.count == 2)
    #expect(timers[0].isCancelled && !timers[1].isCancelled)
    #expect(first.phase == .listening && second.phase == .processing)
    state.showAnswer("reply")
    second.refresh()
    #expect(timers[1].isCancelled && second.phase == .reply)
}

@MainActor @Test(arguments: ["cancel", "replace", "answer"])
func textReplyWaitRetiresWithItsRequest(reason: String) throws {
    let island = doubaoIsland(FakeMic())
    let state = island.state
    let client = try #require(state.session)
    var scheduled: DispatchWorkItem?
    island.scheduleReplyTimeout = { scheduled = $0 }
    state.draft = "synthetic"
    island.submit()
    let timeout = try #require(scheduled)
    switch reason {
    case "cancel": state.cancelCaptureInput()
    case "replace":
        state.session = ClientSession(config: SessionConfig())
        client.events.disconnected("old session")
    default: state.showAnswer("reply")
    }
    island.refresh()
    #expect(timeout.isCancelled && island.phase != .problem && !state.answerIsProblem)
}

@MainActor @Test
func choosingPrivateAppDoesNotStartTheTextReplyTimerUntilSent() throws {
    let island = doubaoIsland(FakeMic())
    let state = island.state
    let client = try #require(state.session)
    state.session = nil
    state.quietSessions = true
    state.status = .connecting
    state.captureMode = .app
    state.privateApp = ""
    state.showSettings = { _ in }
    state.arkFrameReady = false
    var timers: [DispatchWorkItem] = []
    var submitted = 0
    island.scheduleReplyTimeout = { timers.append($0) }
    client.connection.sentTap = { if $0.type == EventType.inputTextAppend { submitted += 1 } }

    state.draft = "synthetic"
    island.submit()
    #expect(state.awaitingTargetRequest != nil && island.phase == .problem && timers.isEmpty)
    state.privateApp = "Fixture"
    island.refresh()
    #expect(state.pendingText.count == 1 && timers.isEmpty && submitted == 0)

    state.quietSessions = false
    state.session = client
    state.status = .connected
    deliverWakeFrame(client)
    island.refresh()
    #expect(timers.count == 1 && submitted == 1 && island.phase == .processing)
}

@MainActor @Test(arguments: [false, true])
func aClearedResponseDoesNotReviveTheOriginalTextTimer(problem: Bool) throws {
    let island = doubaoIsland(FakeMic())
    let state = island.state
    var scheduled: DispatchWorkItem?
    island.scheduleReplyTimeout = { scheduled = $0 }
    state.draft = "synthetic"
    island.submit()
    let timeout = try #require(scheduled)
    if problem { state.showProblem("rejected") } else { state.showAnswer("reply") }
    state.answer = nil
    state.answerIsProblem = false
    island.refresh()
    #expect(timeout.isCancelled && island.phase != .problem)
}

@MainActor @Test(arguments: ["Working", "Thinking", "task", "Listening"])
func progressSupersedesAReplyWaitBeforeTheNextRefresh(event: String) throws {
    let island = doubaoIsland(FakeMic())
    let state = island.state
    let client = try #require(state.session)
    var scheduled: DispatchWorkItem?
    island.scheduleReplyTimeout = { scheduled = $0 }
    state.live = true
    state.liveReady = true
    state.draft = "synthetic"
    island.submit()
    let timeout = try #require(scheduled)

    // The island merges published changes, including a fast return to listening.
    if event == "task" {
        client.events.task(TaskUpdated(taskID: "fixture", state: "active", title: "synthetic"))
        client.events.task(TaskUpdated(taskID: "fixture", state: "done", title: "synthetic"))
    } else if event != "Listening" {
        client.events.label(LabelUpdated(label: event))
    }
    client.events.label(LabelUpdated(label: "Listening"))
    island.refresh()
    if event == "Listening" {
        #expect(!timeout.isCancelled && island.phase == .processing)
    } else {
        #expect(timeout.isCancelled)
        timeout.perform()
        #expect(island.phase != .problem)
    }
}

@MainActor @Test
func retryAfterAFrameTimeoutStartsItsOwnWaitOnlyOnDelivery() throws {
    let island = doubaoIsland(FakeMic())
    let state = island.state
    let client = try #require(state.session)
    var timers: [DispatchWorkItem] = []
    var sent = 0
    island.scheduleReplyTimeout = { timers.append($0) }
    client.connection.sentTap = { if $0.type == EventType.inputTextAppend { sent += 1 } }
    state.arkFrameReady = false
    state.draft = "retry"
    island.submit()
    let first = state.pendingTicket
    state.expirePending(first)
    island.refresh()
    #expect(state.draft == "retry" && state.arkCaptureIssue != nil && timers.isEmpty && sent == 0)

    island.submit()
    state.expirePending(first)
    island.refresh()
    #expect(state.pendingText.count == 1 && timers.isEmpty && sent == 0)
    deliverWakeFrame(client)
    island.refresh()
    #expect(sent == 1 && timers.count == 1)
    #expect(island.textWaitLabel == tr("等待回复", "Waiting for a reply"))
    state.showAnswer("done")
    island.refresh()
    #expect(timers.first?.isCancelled == true && island.phase == .reply)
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
        state.mode = state.mode == .drive ? .background : .drive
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
    island.toggleLive()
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

@MainActor @Test(arguments: [false, true], [MicStreamer.StartError.noInputDevice, .unavailable])
func explicitSpeechActionsOfferTypingWhenTheMicrophoneCannotStart(useLive: Bool, error: MicStreamer.StartError) {
    let mic = FakeMic()
    mic.hasInputDevice = error != .noInputDevice
    mic.startError = error
    let island = doubaoIsland(mic)
    let state = island.state
    var now: TimeInterval = 0
    state.audioClock = { now }
    if useLive {
        island.toggleLive()
    } else {
        island.send(.beginSpeech)
    }
    let expected = error == .noInputDevice
        ? tr("未检测到麦克风，可直接打字。", "No microphone found. Type instead.")
        : tr("麦克风暂不可用，可直接打字。", "Microphone unavailable. Type instead.")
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

@MainActor @Test func midSessionMicrophoneFailureEndsLiveImmediatelyAndIgnoresStaleFailures() async {
    let mic = FakeMic()
    let state = watchState(mic)
    state.setLive(true)
    #expect(state.live && mic.starts == 1)
    let firstFailure = mic.onFailure

    mic.fail(MicStreamer.StartError.noInputDevice)
    await withCheckedContinuation { c in DispatchQueue.main.async { c.resume() } }
    #expect(!state.live && mic.stops == 1)
    #expect(state.overlay.model.state == .error)
    #expect(state.overlay.model.labelText == state.microphoneFailureMessage(MicStreamer.StartError.noInputDevice))

    state.setLive(true)
    #expect(state.live && mic.starts == 2)
    firstFailure?(MicStreamer.StartError.unavailable)
    await withCheckedContinuation { c in DispatchQueue.main.async { c.resume() } }
    #expect(state.live && mic.stops == 1)
    state.endLive(notify: false)
}

@MainActor @Test func pushToTalkMicrophoneFailureDiscardsAudioInsteadOfSubmitting() async throws {
    let mic = FakeMic()
    let state = watchState(mic)
    let client = try #require(state.session)
    client.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: [
        "session": "s1",
        "discard_audio": true,
    ]))
    var sent: [Envelope] = []
    client.connection.sentTap = { sent.append($0) }

    state.startListening()
    #expect(state.listening && mic.starts == 1)
    mic.emit(Data(repeating: 1, count: 960))

    mic.fail(MicStreamer.StartError.unavailable)
    await withCheckedContinuation { c in DispatchQueue.main.async { c.resume() } }

    #expect(!state.listening && mic.stops == 1)
    #expect(state.overlay.model.state == .error)
    #expect(state.overlay.model.labelText == state.microphoneFailureMessage(MicStreamer.StartError.unavailable))
    let ends = sent.filter { $0.type == EventType.inputAudioEnd }
    try #require(ends.count == 1)
    #expect(ends[0].data["discard"] == .bool(true))
    #expect(ends[0].data["pointer"] == nil)
}

@MainActor @Test func pushToTalkKeyReleaseAfterBackgroundFailureDiscardsInsteadOfSubmitting() async throws {
    let mic = FakeMic()
    let state = watchState(mic)
    let client = try #require(state.session)
    client.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: [
        "session": "s1",
        "discard_audio": true,
    ]))
    var sent: [Envelope] = []
    client.connection.sentTap = { sent.append($0) }

    state.startListening()
    #expect(state.listening && mic.starts == 1)
    mic.emit(Data(repeating: 1, count: 960))

    // Simulate background thread invoking onFailure, then user releasing the key
    // on the main thread before the queued main-actor failure block runs.
    let notified = DispatchSemaphore(value: 0)
    DispatchQueue.global().async {
        mic.fail(MicStreamer.StartError.unavailable)
        notified.signal()
    }
    #expect(notified.wait(timeout: .now() + 2) == .success)

    state.stopListening()
    await withCheckedContinuation { c in DispatchQueue.main.async { c.resume() } }

    #expect(!state.listening && mic.stops == 1)
    #expect(state.overlay.model.state == .error)
    #expect(state.overlay.model.labelText == state.microphoneFailureMessage(MicStreamer.StartError.unavailable))
    let ends = sent.filter { $0.type == EventType.inputAudioEnd }
    try #require(ends.count == 1)
    #expect(ends[0].data["discard"] == .bool(true))
    #expect(ends[0].data["pointer"] == nil)
}

@MainActor @Test func pushToTalkKeyReleaseOverlappingFailureBeforeOnFailureCallbackDiscardsAudio() async throws {
    let mic = FakeMic()
    let state = watchState(mic)
    let client = try #require(state.session)
    client.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: [
        "session": "s1",
        "discard_audio": true,
    ]))
    var sent: [Envelope] = []
    client.connection.sentTap = { sent.append($0) }

    state.startListening()
    #expect(state.listening && mic.starts == 1)
    let delayedCallback = mic.onFailure
    mic.emit(Data(repeating: 1, count: 960))

    // Simulate failure teardown completing inside mic.stop() (lifecycle lock)
    // while onFailure has not yet been delivered to AppState.
    mic.onStopHook = { mic.lastFailure = MicStreamer.StartError.unavailable }
    state.stopListening()
    delayedCallback?(MicStreamer.StartError.unavailable)
    await withCheckedContinuation { c in DispatchQueue.main.async { c.resume() } }

    #expect(!state.listening && mic.stops == 1)
    #expect(state.overlay.model.state == .error)
    #expect(state.overlay.model.labelText == state.microphoneFailureMessage(MicStreamer.StartError.unavailable))
    let ends = sent.filter { $0.type == EventType.inputAudioEnd }
    try #require(ends.count == 1)
    #expect(ends[0].data["discard"] == .bool(true))
    #expect(ends[0].data["pointer"] == nil)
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

@MainActor @Test
func continuousVoiceRecoversWithoutReplayingAudioAndPauseCancelsRetry() throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let client = try #require(state.session)
    state.seedRealtime = true
    state.keyIsSaved = { $0 != BrainLaunch.jevKey }
    state.consent.accept(state.recipients(includeLive: true))
    client.events.connected(SessionCreated(session: "seed", provider: LiveProviders.doubao,
                                           decider: "local", stt: "off", voice_local: false))
    var sent: [Envelope] = []
    client.connection.sentTap = { sent.append($0) }
    var retries: [DispatchWorkItem] = []
    state.scheduleReconnect = { _, work in retries.append(work) }
    func ready() {
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.seedRealtime)]))
    }
    func drop() {
        client.handle(Envelope(type: EventType.liveState, ts: 2, data: [
            "on": false, "provider": .string(LiveProviders.seedRealtime), "error": "live session closed"]))
    }
    island.send(.invoke)
    ready()
    try #require(state.liveReady)
    island.send(.stop)
    #expect(state.live && state.liveReady && mic.stops == 0)
    #expect(sent.last?.type == EventType.inputNack && sent.last?.data["scope"]?.string == "user-input")
    drop()
    #expect(state.live && !state.liveReady && mic.stops == 0)
    mic.emit()
    try #require(retries.count == 1)
    retries.removeFirst().perform()
    #expect(sent.filter { $0.type == EventType.liveStart }.count == 2)
    ready()
    #expect(state.liveReady && mic.starts == 1 && client.connection.sentFrames == 0)
    drop()
    try #require(retries.count == 1)
    state.setLive(false)
    retries.removeFirst().perform()
    #expect(!state.live && mic.stops == 1)
    #expect(sent.filter { $0.type == EventType.liveStart }.count == 2)
}

@MainActor @Test
func continuousVoicePauseStaysMutedUntilExplicitInvokeOrToggle() throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    island.send(.invoke)
    try #require(island.state.live)
    island.toggleLive()
    island.send(.dismiss)
    island.refresh()
    // Passive refreshes never auto-resume while paused.
    #expect(!island.state.live && island.state.listeningPaused && !island.state.canInvokeLive)
    #expect(mic.starts == 1 && mic.stops == 1)
    // Explicitly invoking the island (e.g. global summon shortcut) lifts the pause and resumes listening.
    island.send(.invoke)
    #expect(island.state.live && !island.state.listeningPaused && mic.starts == 2)
    island.toggleLive()
    #expect(!island.state.live && island.state.listeningPaused && mic.stops == 2)
}

@MainActor @Test
func continuousVoiceRetryBacksOffAndStopsOnAuthFailure() throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let client = try #require(state.session)
    state.seedRealtime = true
    state.keyIsSaved = { $0 != BrainLaunch.jevKey }
    state.consent.accept(state.recipients(includeLive: true))
    client.events.connected(SessionCreated(session: "seed", provider: LiveProviders.doubao,
                                           decider: "local", stt: "off", voice_local: false))
    var retries: [DispatchWorkItem] = []
    var delays: [Double] = []
    state.scheduleReconnect = { delay, work in delays.append(delay); retries.append(work) }
    island.send(.invoke)
    client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
        "on": true, "provider": .string(LiveProviders.seedRealtime)]))
    for reason in ["live session closed", "ProviderError: Seed-Realtime connection timed out"] {
        client.handle(Envelope(type: EventType.liveState, ts: 2, data: [
            "on": false, "provider": .string(LiveProviders.seedRealtime), "error": .string(reason)]))
        try #require(retries.count == 1)
        retries.removeFirst().perform()
    }
    #expect(delays == [1, 2])
    client.handle(Envelope(type: EventType.liveState, ts: 3, data: [
        "on": false, "provider": .string(LiveProviders.seedRealtime), "error": "ProviderError: missing key"]))
    #expect(retries.isEmpty && !state.live && mic.stops == 1)
}

@MainActor @Test
func continuousVoiceRevokedPermissionBlocksRecovery() throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let client = try #require(state.session)
    state.seedRealtime = true
    state.keyIsSaved = { $0 != BrainLaunch.jevKey }
    state.consent.accept(state.recipients(includeLive: true))
    client.events.connected(SessionCreated(session: "seed", provider: LiveProviders.doubao,
                                           decider: "local", stt: "off", voice_local: false))
    var retries: [DispatchWorkItem] = []
    state.scheduleReconnect = { _, work in retries.append(work) }
    var starts = 0
    client.connection.sentTap = { if $0.type == EventType.liveStart { starts += 1 } }
    island.send(.invoke)
    client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
        "on": true, "provider": .string(LiveProviders.seedRealtime)]))
    client.handle(Envelope(type: EventType.liveState, ts: 2, data: [
        "on": false, "provider": .string(LiveProviders.seedRealtime), "error": "live session closed"]))
    try #require(retries.count == 1)
    state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .denied) }
    retries.removeFirst().perform()
    #expect(starts == 1 && !state.live && mic.stops == 1)
}

@MainActor @Test
func continuousVoiceOverlayStopKeepsStream() throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
    client.voice = SilentVoiceOutput()
    state.session = client
    state.wire(client)
    client.bindOverlay()
    island.send(.invoke)
    client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
        "on": true, "provider": .string(LiveProviders.doubao)]))
    try #require(state.liveReady)
    state.overlay.model.onStop?()
    #expect(state.liveReady && !client.stopped && mic.stops == 0)
    client.userStop()
    #expect(!state.live && mic.stops == 1)
}

@MainActor @Test
func hostedVoiceConsentStopReconnectAndFreeze() {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let client = state.session!
    state.provider = RaixisAccount.providerName
    state.model = RaixisAccount.defaultModel
    state.raixisStatus = .signedIn(.init(email: "", displayName: "", credits: 2))
    state.consent.accept(state.recipients(includeLive: true))
    #expect(state.selectedLiveProvider == state.providerSpec)
    let profile = RaixisAccount.Profile.parse(Data(#"{"ok":true,"authenticated":true,"realtime_available":true,"credits":2}"#.utf8))!
    state.raixisStatus = .signedIn(profile)
    #expect(!state.consent.covers(state.recipients(includeLive: true)))
    #expect(state.hostedVoice && !state.missingSeedVoiceKey && state.keyAccountsForBrain.isEmpty)
    #expect(!state.directRealtimeActions)
    state.consent.accept(state.recipients(includeLive: true))
    client.events.connected(SessionCreated(session: "local", provider: state.providerSpec,
                                           decider: "local", stt: "off", voice_local: false))
    var sent: [Envelope] = []
    client.connection.sentTap = { sent.append($0) }
    var retries: [DispatchWorkItem] = []
    state.scheduleReconnect = { _, work in retries.append(work) }
    island.send(.invoke)
    let provider = LiveProviders.raixisRealtime
    #expect(sent.last?.data["provider"]?.string == provider)
    func ready() {
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: ["on": true, "provider": .string(provider)]))
    }
    func drop() {
        client.handle(Envelope(type: EventType.liveState, ts: 2, data: [
            "on": false, "provider": .string(provider), "error": "live session closed"]))
    }
    ready()
    // Hosted ASR can deliver a transcript without a user activity event.
    client.handle(Envelope(type: EventType.liveTranscript, ts: 2, data: [
        "role": "agent", "text": "已记下暗号", "final": true]))
    #expect(state.answer == "已记下暗号")
    client.handle(Envelope(type: EventType.liveTranscript, ts: 3, data: [
        "role": "user", "text": "打开归档文件夹", "final": true]))
    #expect(state.answer == nil)
    state.showAnswer("上一轮回复")
    client.handle(Envelope(type: EventType.taskUpdated, ts: 4, data: [
        "task_id": 92, "state": "active", "title": "打开归档文件夹", "origin": "user"]))
    client.handle(Envelope(type: EventType.taskUpdated, ts: 5, data: [
        "task_id": 92, "state": "stopped", "title": "打开归档文件夹", "origin": "user"]))
    #expect(state.answer == nil)
    island.send(.stop)
    #expect(state.liveReady && state.live && mic.stops == 0)
    drop()
    #expect(retries.count == 1 && !state.liveReady && state.live)
    retries.first?.perform()
    ready()
    #expect(sent.filter { $0.type == EventType.liveStart }.count == 2)
    drop()
    island.toggleLive()
    retries.last?.perform()
    #expect(state.listeningPaused && !state.live && mic.stops == 1)
    #expect(sent.filter { $0.type == EventType.liveStart }.count == 2)
    island.toggleLive()
    #expect(state.live && mic.starts == 2)
    island.toggleLive()
}

@MainActor @Test
func hostedVoicePauseListeningGuidanceAndIslandLayout() {
    _ = NSApplication.shared
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let client = state.session!
    state.provider = RaixisAccount.providerName
    state.model = RaixisAccount.defaultModel
    state.raixisStatus = .signedIn(.init(email: "", displayName: "", credits: 2))
    state.consent.accept(state.recipients(includeLive: true))
    let profile = RaixisAccount.Profile.parse(Data(#"{"ok":true,"authenticated":true,"realtime_available":true,"credits":2}"#.utf8))!
    state.raixisStatus = .signedIn(profile)
    #expect(state.hostedVoice)
    #expect(state.seedRealtimeNote.contains(tr("暂停聆听", "pause listening")))
    #expect(!state.seedRealtimeNote.contains("冻结"))
    #expect(state.seedRealtimeNote.contains(tr("不说话", "silent")))
    #expect(state.seedRealtimeNote.localizedCaseInsensitiveContains("token"))
    state.showDisclosure = {}
    client.events.connected(SessionCreated(session: "local", provider: state.providerSpec,
                                           decider: "local", stt: "off", voice_local: false))
    island.send(.invoke)
    #expect(state.needsDisclosure && state.disclosureText.contains(state.seedRealtimeNote))

    state.consent.accept(state.shownRecipients)
    state.needsDisclosure = false
    island.send(.invoke)
    defer { if state.live { island.toggleLive() } }
    client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
        "on": true, "provider": .string(LiveProviders.raixisRealtime)]))
    island.refresh()
    #expect(island.phase == .listening && state.live && state.hostedVoice)
    // Idle live listening hides the task-stop control so pause listening is the rightmost action.
    #expect(!AgentIsland.showsTaskStop(phase: island.phase, state: state))
    let listeningSize = island.size
    #expect(listeningSize.width >= 412)
    let listeningView = NSHostingView(rootView: AgentIsland(session: island))
    #expect(listeningView.fittingSize == listeningSize)

    // While a task is actually running, the compact task-stop icon appears alongside pause listening.
    client.handle(Envelope(type: EventType.taskUpdated, ts: 2, data: [
        "task_id": 99, "state": "active", "title": "打开备忘录", "origin": "user"]))
    island.refresh()
    #expect(island.phase == .processing || island.phase == .working)
    #expect(AgentIsland.showsTaskStop(phase: island.phase, state: state))
    let workingView = NSHostingView(rootView: AgentIsland(session: island))
    #expect(workingView.fittingSize == island.size)
    client.handle(Envelope(type: EventType.taskUpdated, ts: 3, data: [
        "task_id": 99, "state": "done", "title": "打开备忘录", "origin": "user"]))

    // Reply while still listening keeps task-stop hidden.
    state.showAnswer("已完成")
    island.refresh()
    #expect(island.phase == .reply && state.live)
    #expect(!AgentIsland.showsTaskStop(phase: island.phase, state: state))
    let replyView = NSHostingView(rootView: AgentIsland(session: island))
    #expect(replyView.fittingSize == island.size)
    state.answer = nil

    // Clicking keyboard toggles in-place typing with identical 412x58 geometry and right controls intact.
    island.toggleEditing()
    #expect(island.phase == .typing && state.live && island.size == listeningSize)
    #expect(!AgentIsland.showsTaskStop(phase: island.phase, state: state))
    let liveTypingView = NSHostingView(rootView: AgentIsland(session: island))
    #expect(liveTypingView.fittingSize == island.size)
    // Clicking keyboard again returns smoothly to live listening.
    island.toggleEditing()
    #expect(island.phase == .listening && state.live && island.size == listeningSize)

    // Pausing stays in-place on .listening (zero view/phase switch, no mode chip, no extra close button).
    island.toggleLive()
    island.refresh()
    #expect(state.listeningPaused && !state.live && island.phase == .listening)
    #expect(!AgentIsland.showsTaskStop(phase: island.phase, state: state))
    #expect(island.size == listeningSize)
    let pausedView = NSHostingView(rootView: AgentIsland(session: island))
    #expect(pausedView.fittingSize == island.size)

    // In-place typing while paused also keeps identical geometry and toggles right back to paused listening.
    island.toggleEditing()
    #expect(island.phase == .typing && state.listeningPaused && !state.live && island.size == listeningSize)
    let pausedTypingView = NSHostingView(rootView: AgentIsland(session: island))
    #expect(pausedTypingView.fittingSize == island.size)
    island.toggleEditing()
    #expect(island.phase == .listening && state.listeningPaused && !state.live && island.size == listeningSize)
}

private final class FakeSpeechForSkydive: SpeechEngine {
    let name = "fake"
    var spoken: [String] = []
    func speak(_ text: String) { spoken.append(text) }
    func stop() {}
}

@MainActor @Test
func raixisSkydiveWaitsForFreshOnAndStopsOnAccountChange() throws {
    let mic = FakeMic()
    let island = doubaoIsland(mic)
    let state = island.state
    let client = try #require(state.session)
    state.provider = RaixisAccount.providerName
    state.model = RaixisAccount.defaultModel
    state.applyBrainSettings = {}
    let enabled = RaixisAccount.Profile(email: "", displayName: "", credits: 2, realtimeAvailable: true, skydiveAvailable: true)
    let legacy = RaixisAccount.Profile(email: "", displayName: "", credits: 2, realtimeAvailable: true)
    state.raixisStatus = .signedIn(enabled)
    state.consent.accept(["Raixis", Disclosure.raixisRealtimeRecipient, "Alibaba Cloud"])
    client.events.connected(SessionCreated(session: "local", provider: state.providerSpec,
                                           decider: "local", stt: "off", voice_local: false))
    client.speakLive = true
    let speech = FakeSpeechForSkydive()
    client.speaker = speech
    var sent: [Envelope] = []
    client.connection.sentTap = { sent.append($0) }
    func report(_ on: Bool, _ provider: String = LiveProviders.raixisSkydive, error: String? = nil) {
        var data: [String: JSONValue] = ["on": .bool(on), "provider": .string(provider)]
        if let error { data["error"] = .string(error) }
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: .object(data)))
    }

    island.send(.invoke)
    #expect(state.needsDisclosure && mic.starts == 0 && sent.isEmpty)
    #expect(state.consent.unaccepted(state.shownRecipients) == [Disclosure.raixisSkydiveRecipient])
    #expect(state.disclosureText.contains(tr("阿里云千问", "Alibaba Cloud Qwen")))
    state.consent.accept(state.shownRecipients)
    state.needsDisclosure = false
    state.recordSkydive()
    #expect(!state.live && !state.reviewingReplay)
    island.send(.invoke)
    let start = try #require(sent.first { $0.type == EventType.liveStart }).payload(LiveStart.self)
    #expect(start.provider == LiveProviders.raixisSkydive && start.speak == false && start.record_replay == nil)
    mic.emit()
    report(true, LiveProviders.raixisRealtime)
    #expect(!state.liveReady && client.connection.sentFrames == 0)
    report(true)
    #expect(state.liveReady && client.connection.sentFrames == 1)
    #expect(state.liveDetail == tr("千问实时语音", "Qwen Live"))
    client.say("synthetic")
    #expect(speech.spoken.isEmpty)
    state.raixisStatus = .signedIn(enabled)
    #expect(state.liveReady && mic.stops == 0)
    island.send(.stop)
    #expect(state.live && sent.contains { $0.type == EventType.inputNack })
    island.toggleLive()
    #expect(!state.live && mic.stops == 1 && sent.last?.type == EventType.liveStop)
    island.toggleLive()
    mic.emit()
    report(true)
    client.handle(Envelope(type: EventType.liveState, ts: 2, data: ["on": false]))
    report(false)
    #expect(state.live && !state.liveReady && client.connection.sentFrames == 1)
    report(true)
    #expect(state.liveReady && client.connection.sentFrames == 2)
    state.raixisStatus = .signedIn(legacy)
    #expect(!state.live && mic.stops == 2 && sent.last?.type == EventType.liveStop)
    report(false)
    state.raixisStatus = .signedIn(enabled)
    state.setLive(true)
    report(false, error: "Access denied")
    #expect(!state.live && state.answerIsProblem && state.answer == "Access denied")
    #expect(sent.filter { $0.type == EventType.liveStart }.count == 3)
    state.setLive(true)
    report(true)
    state.raixisStatus = .signedOut
    #expect(!state.live && mic.stops == 4 && sent.last?.type == EventType.liveStop)
    report(false)
    report(true)
    #expect(!state.liveReady && !state.live)
}

@MainActor @Test
func raixisSkydiveRejectsLocalSpeechAndAnUnexpectedPlanner() throws {
    let mic = FakeMic()
    let state = doubaoIsland(mic).state
    state.provider = RaixisAccount.providerName
    state.model = RaixisAccount.defaultModel
    state.raixisStatus = .signedIn(.init(email: "", displayName: "", credits: 2, skydiveAvailable: true))
    state.consent.accept(state.recipients(includeLive: true))
    let client = try #require(state.session)
    var starts = 0
    client.connection.sentTap = { if $0.type == EventType.liveStart { starts += 1 } }
    state.voiceLocal = true
    #expect(!state.automaticIslandVoice)
    state.setLive(true)
    state.voiceLocal = false
    client.events.connected(SessionCreated(session: "local", provider: state.providerSpec,
                                           decider: "local", stt: "off", voice_local: true))
    #expect(!state.automaticIslandVoice && !state.shownRecipients.contains(Disclosure.raixisSkydiveRecipient))
    state.setLive(true)
    client.events.connected(SessionCreated(session: "local", provider: "raixis:ep-other",
                                           decider: "local", stt: "off", voice_local: false))
    state.setLive(true)
    #expect(!state.live && mic.starts == 0 && starts == 0)
}
