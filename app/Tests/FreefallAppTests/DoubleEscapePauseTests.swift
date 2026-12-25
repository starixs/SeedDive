import AppKit
import Foundation
import SwiftUI
import Testing
@testable import FreefallApp
@testable import FreefallClient
import FreefallCore

private final class EscapeTestMic: MicrophoneStreaming {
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
struct DoubleEscapePauseTests {
    private func makeOfficialIsland(
        suite: String,
        mic: EscapeTestMic = EscapeTestMic(),
        connect: Bool = true
    ) -> (IslandSession, AppState, ClientSession, EscapeTestMic, UserDefaults) {
        _ = NSApplication.shared
        let store = UserDefaults(suiteName: suite)!
        store.removePersistentDomain(forName: suite)
        let state = AppState(store: store, mic: mic, edition: .official)
        state.quietSessions = true
        state.onboarded = true
        state.raixisStatus = .signedIn(RaixisAccount.Profile(
            email: "u@example.com", displayName: "User", credits: 100,
            realtimeAvailable: true, skydiveAvailable: true
        ))
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        state.recordReadiness = { _ in }
        state.startAudioWatch = { _ in {} }
        state.tasks = []

        var cfg = SessionConfig()
        cfg.inputTap = false
        cfg.captureEnabled = false
        let client = ClientSession(config: cfg, overlay: state.overlay)
        state.session = client
        state.wire(client)
        state.status = connect ? .connected : .connecting
        state.arkFrameReady = connect
        let island = IslandSession(state: state)
        return (island, state, client, mic, store)
    }

    @Test func doubleEscapeWhileLivePausesInPlaceWithoutFallingBackToReady() {
        let suite = "DoubleEscapePauseTests.live.\(UUID().uuidString)"
        let (island, state, client, mic, store) = makeOfficialIsland(suite: suite)
        defer { store.removePersistentDomain(forName: suite); client.close() }
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)]))
        island.refresh()
        #expect(state.live && !state.listeningPaused && island.phase == .listening && mic.starts == 1)
        let liveSize = island.size
        #expect(liveSize.width >= 412)

        client.userInput(.killAll)
        island.refresh()

        #expect(!state.live)
        #expect(state.listeningPaused)
        #expect(mic.stops == 1)
        #expect(sent.contains { $0.type == EventType.liveStop })
        #expect(island.phase == .listening)
        #expect(island.signal == .idle)
        #expect(island.size == liveSize)
        #expect(!state.canInvokeLive)

        let view = NSHostingView(rootView: AgentIsland(session: island))
        #expect(view.fittingSize == liveSize)

        // Summoning with the shortcut while paused lifts the pause and resumes listening immediately.
        island.send(.invoke)
        #expect(state.live && !state.listeningPaused && island.phase == .listening && mic.starts == 2)
    }

    @Test func pausedIslandAutoDismissesAfterQuietDelayAndShortcutResumesFromHidden() async throws {
        let suite = "DoubleEscapePauseTests.autodismiss.\(UUID().uuidString)"
        let (island, state, client, mic, store) = makeOfficialIsland(suite: suite)
        defer { store.removePersistentDomain(forName: suite); client.close() }
        island.pausedDismissDelay = 0.05
        island.isMenuOpen = { false }

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)]))
        island.refresh()
        #expect(state.live && island.phase == .listening && mic.starts == 1)

        // Active listening must NEVER auto-dismiss.
        try await Task.sleep(for: .milliseconds(100))
        #expect(island.phase == .listening && state.live)

        // Double-Esc pauses in-place, then the island auto-dismisses after the quiet delay.
        client.userInput(.killAll)
        island.refresh()
        #expect(!state.live && state.listeningPaused && island.phase == .listening && mic.stops == 1)
        try await Task.sleep(for: .milliseconds(120))
        #expect(island.phase == .hidden && !state.live && state.listeningPaused)

        // Passive wake remains blocked while paused, but explicit summon shortcut clears pause & resumes.
        #expect(!state.canInvokeLive)
        island.send(.invoke)
        #expect(state.live && !state.listeningPaused && island.phase == .listening && mic.starts == 2)
    }

    @Test func pausedIslandAutoDismissRespectsHoverMenuAndTyping() async throws {
        let suite = "DoubleEscapePauseTests.guards.\(UUID().uuidString)"
        let (island, state, client, _, store) = makeOfficialIsland(suite: suite)
        defer { store.removePersistentDomain(forName: suite); client.close() }
        var menuOpen = false
        island.pausedDismissDelay = 0.05
        island.isMenuOpen = { menuOpen }

        island.send(.invoke)
        island.hover(true)
        island.toggleLive()
        #expect(!state.live && state.listeningPaused && island.phase == .listening)

        // Hovering keeps the paused island on screen.
        try await Task.sleep(for: .milliseconds(100))
        #expect(island.phase == .listening)

        // Moving pointer into the open ••• menu keeps the island visible.
        menuOpen = true
        island.hover(false)
        try await Task.sleep(for: .milliseconds(100))
        #expect(island.phase == .listening)

        // Typing in-place cancels auto-dismiss until returning to paused listening.
        menuOpen = false
        island.toggleEditing()
        #expect(island.phase == .typing)
        try await Task.sleep(for: .milliseconds(100))
        #expect(island.phase == .typing)

        // Exiting typing re-arms the quiet delay and tucks the island away cleanly.
        island.toggleEditing()
        #expect(island.phase == .listening)
        try await Task.sleep(for: .milliseconds(120))
        #expect(island.phase == .hidden && state.listeningPaused)
    }

    @Test func doubleEscapeWhileWorkingOrApprovingStopsTaskAndLandsOnPausedBar() throws {
        let suite = "DoubleEscapePauseTests.working.\(UUID().uuidString)"
        let (island, state, client, mic, store) = makeOfficialIsland(suite: suite)
        defer { store.removePersistentDomain(forName: suite); client.close() }

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)]))
        state.label = .working
        client.handle(Envelope(type: EventType.taskUpdated, ts: 2, data: [
            "task_id": 7, "state": "active", "title": "打开备忘录", "origin": "user"]))
        state.overlay.model.requestConfirm(id: "c1", summary: "点击发送？", countdown: 10)
        island.refresh()
        #expect(island.phase == .approval && state.pendingDecision != nil)

        client.userInput(.killAll)
        #expect(state.pendingDecision == nil)
        #expect(!state.live && state.listeningPaused && mic.stops == 1)
        #expect(state.label == .paused)

        client.handle(Envelope(type: EventType.taskUpdated, ts: 3, data: [
            "task_id": 7, "state": "stopped", "title": "打开备忘录", "origin": "user"]))
        island.refresh()
        #expect(island.phase == .listening && !state.live && state.listeningPaused)
    }

    @Test func doubleEscapeDuringAwaitingLiveStartCancelsAndPausesInPlace() {
        let suite = "DoubleEscapePauseTests.awaiting.\(UUID().uuidString)"
        let (island, state, client, mic, store) = makeOfficialIsland(suite: suite, connect: false)
        defer { store.removePersistentDomain(forName: suite); client.close() }

        island.send(.invoke)
        #expect(state.awaitingLiveStart && !state.live && island.phase == .listening)

        client.userInput(.killAll)
        island.refresh()

        #expect(!state.awaitingLiveStart && !state.live && state.listeningPaused)
        #expect(mic.starts == 0)
        #expect(island.phase == .listening)
    }

    @Test func doubleEscapeWhileTypingExitsEditingPreservesDraftAndPausesInPlace() {
        let suite = "DoubleEscapePauseTests.typing.\(UUID().uuidString)"
        let (island, state, client, mic, store) = makeOfficialIsland(suite: suite)
        defer { store.removePersistentDomain(forName: suite); client.close() }

        island.send(.invoke)
        island.toggleEditing()
        state.draft = "帮我总结这段文字"
        island.refresh()
        #expect(island.phase == .typing && state.live)
        let unifiedSize = island.size

        client.userInput(.killAll)
        island.refresh()

        #expect(!state.live && state.listeningPaused && mic.stops == 1)
        #expect(island.phase == .listening && island.size == unifiedSize)
        #expect(state.draft == "帮我总结这段文字")
    }

    @Test func doubleEscapeWhileHiddenAndIdleDoesNotPopOpenOrBlockNextInvoke() {
        let suite = "DoubleEscapePauseTests.hidden.\(UUID().uuidString)"
        let (island, state, client, mic, store) = makeOfficialIsland(suite: suite)
        defer { store.removePersistentDomain(forName: suite); client.close() }

        #expect(island.phase == .hidden && !state.live && !state.listeningPaused)
        client.userInput(.killAll)
        island.refresh()

        #expect(island.phase == .hidden && !state.listeningPaused && mic.starts == 0)
        #expect(state.canInvokeLive)
        island.send(.invoke)
        #expect(state.live && island.phase == .listening && mic.starts == 1)
    }

    @Test func unifiedModeRetiresLegacyInvitationReadyAndStandaloneTypingWindows() {
        let suite = "DoubleEscapePauseTests.retire.\(UUID().uuidString)"
        let mic = EscapeTestMic()
        let (island, state, client, _, store) = makeOfficialIsland(suite: suite, mic: mic)
        defer { store.removePersistentDomain(forName: suite); client.close() }

        // Post-onboarding / first launch invite never opens the legacy .invitation card
        // and never starts the microphone prematurely.
        island.invite()
        #expect(island.phase == .listening && !state.live && !state.awaitingLiveStart && mic.starts == 0)
        let unifiedSize = island.size
        #expect(unifiedSize.width >= 412)
        let inviteView = NSHostingView(rootView: AgentIsland(session: island))
        #expect(inviteView.fittingSize == unifiedSize)

        // Missing-microphone fallback opens unified in-place typing (412x58), not the 456x64 legacy bar.
        mic.hasInputDevice = false
        island.send(.invoke)
        #expect(island.phase == .typing && island.size == unifiedSize && mic.starts == 0)
        let typingView = NSHostingView(rootView: AgentIsland(session: island))
        #expect(typingView.fittingSize == unifiedSize)
        // Clicking keyboard again returns directly to the unified paused pill.
        island.toggleEditing()
        #expect(island.phase == .listening && island.size == unifiedSize)

        // Switching mode while visible cancels live without ever falling back to .ready.
        mic.hasInputDevice = true
        island.send(.invoke)
        #expect(state.live && mic.starts == 1)
        state.mode = state.mode == .drive ? .background : .drive
        island.refresh()
        #expect(!state.live && island.phase == .listening && island.size == unifiedSize)

        // Stopping a paused-mode task keeps the unified paused bar visible.
        island.toggleLive()
        #expect(state.live)
        state.pauseListening()
        #expect(state.listeningPaused && !state.live)
        // Submitting text while paused still transitions to .processing while waiting for reply.
        island.toggleEditing()
        state.draft = "看看屏幕上有什么"
        island.submit()
        #expect(island.phase == .processing && !state.live && state.listeningPaused)
        island.send(.stop)
        #expect(island.phase == .listening && !state.live && state.listeningPaused)
    }
}
