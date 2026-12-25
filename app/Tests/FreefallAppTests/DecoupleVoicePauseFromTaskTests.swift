import AppKit
import Foundation
import SwiftUI
import Testing
@testable import FreefallApp
@testable import FreefallClient
import FreefallCore

private final class ShortcutDecoupleTestMic: MicrophoneStreaming {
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
struct DecoupleVoicePauseFromTaskTests {
    private func makeOfficialIsland(
        suite: String,
        mic: ShortcutDecoupleTestMic = ShortcutDecoupleTestMic(),
        mode: InputMode = .guide
    ) -> (IslandSession, AppState, ClientSession, ShortcutDecoupleTestMic, UserDefaults) {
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
        cfg.mode = mode
        cfg.inputTap = false
        cfg.captureEnabled = false
        let client = ClientSession(config: cfg, overlay: state.overlay)
        state.session = client
        state.wire(client)
        state.status = .connected
        state.arkFrameReady = true
        client.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: [
            "session": "s1",
            "discard_audio": true,
        ]))
        let island = IslandSession(state: state)
        return (island, state, client, mic, store)
    }

    @Test func ownIslandClickDoesNotInterruptRunningDriveTaskWhileOutsideClickDoes() {
        let suite = "DecoupleVoicePauseFromTaskTests.islandClick.\(UUID().uuidString)"
        let (island, state, client, _, store) = makeOfficialIsland(suite: suite, mode: .drive)
        defer { store.removePersistentDomain(forName: suite); client.close() }
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }
        client.ownWindowCheck = { x, y in x >= 400 && x <= 820 && y >= 10 && y <= 70 }

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Working"]))
        island.refresh()
        sent.removeAll()

        // Clicking inside our own StarDive island must NOT interrupt the running drive task.
        let insideClick = ObservedInput(kind: .mouseDown, keyCode: nil, userData: 0, time: 1.0, x: 780, y: 40)
        client.handleTakeoverDecision(.interrupt, insideClick)
        #expect(!sent.contains { $0.type == EventType.inputNack })
        #expect(state.label == .working)

        // Clicking outside our island still immediately interrupts (safety preserved).
        let outsideClick = ObservedInput(kind: .mouseDown, keyCode: nil, userData: 0, time: 1.1, x: 200, y: 400)
        client.handleTakeoverDecision(.interrupt, outsideClick)
        #expect(sent.contains { $0.type == EventType.inputNack })
    }

    @Test func leftShiftVoiceAndTaskShortcutsExemptFromDriveTakeoverWhileRightShiftInterrupts() async throws {
        let suite = "DecoupleVoicePauseFromTaskTests.leftShiftExempt.\(UUID().uuidString)"
        let (island, state, client, mic, store) = makeOfficialIsland(suite: suite, mode: .drive)
        defer { store.removePersistentDomain(forName: suite); client.close() }
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }
        client.exemptShortcuts = [.defaultVoiceToggle, .defaultTaskToggle]
        client.muteModifierGrace = 0.08

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Working"]))
        island.refresh()
        sent.removeAll()

        let shiftBit = Shortcut.defaultVoiceToggle.cgModifierFlags
        let leftShiftRaw = shiftBit | Shortcut.deviceLeftShiftMask
        let rightShiftRaw = shiftBit | Shortcut.deviceRightShiftMask

        // 1. Pressing Left Shift (prefix of Left Shift + Z / X) -> deferred, no immediate NACK.
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: nil, userData: 0, time: 1.0, flags: shiftBit, rawFlags: leftShiftRaw))
        #expect(!sent.contains { $0.type == EventType.inputNack })

        // 2. Left Shift + Z fires -> exempted, sends live.stop(keep_task: true) and keeps task running!
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .keyDown, keyCode: 6, userData: 0, time: 1.02, flags: nil, rawFlags: leftShiftRaw))
        island.wakeOrToggleVoice()
        #expect(state.listeningPaused && !state.live && mic.stops == 1)
        #expect(!sent.contains { $0.type == EventType.inputNack })
        #expect(sent.contains { $0.type == EventType.liveStop && $0.data["keep_task"]?.bool == true })

        // 3. Releasing Left Shift right after Left Shift + Z must NOT interrupt either.
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: nil, userData: 0, time: 1.05, flags: 0, rawFlags: 0))
        try await Task.sleep(for: .milliseconds(120))
        #expect(!sent.contains { $0.type == EventType.inputNack })
        #expect(state.label == .working && island.phase == .working)

        // 4. Left Shift + X fires -> exempted from takeover so task stops cleanly without touching mute state!
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: nil, userData: 0, time: 1.5, flags: shiftBit, rawFlags: leftShiftRaw))
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .keyDown, keyCode: 7, userData: 0, time: 1.52, flags: nil, rawFlags: leftShiftRaw))
        #expect(!sent.contains { $0.type == EventType.inputNack })

        // 5. Right Shift alone (for typing capital letters) interrupts IMMEDIATELY.
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: nil, userData: 0, time: 2.0, flags: shiftBit, rawFlags: rightShiftRaw))
        #expect(sent.contains { $0.type == EventType.inputNack })
    }

    @Test func holdingLeftShiftAloneWithoutZOrXStillInterruptsAfterGraceWindow() async throws {
        let suite = "DecoupleVoicePauseFromTaskTests.leftShiftExpire.\(UUID().uuidString)"
        let (island, _, client, _, store) = makeOfficialIsland(suite: suite, mode: .drive)
        defer { store.removePersistentDomain(forName: suite); client.close() }
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }
        client.exemptShortcuts = [.defaultVoiceToggle, .defaultTaskToggle]
        client.muteModifierGrace = 0.05

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Working"]))
        island.refresh()
        sent.removeAll()

        let shiftBit = Shortcut.defaultVoiceToggle.cgModifierFlags
        let leftShiftRaw = shiftBit | Shortcut.deviceLeftShiftMask
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: nil, userData: 0, time: 1.0, flags: shiftBit, rawFlags: leftShiftRaw))
        #expect(!sent.contains { $0.type == EventType.inputNack })

        try await Task.sleep(for: .milliseconds(110))
        #expect(sent.contains { $0.type == EventType.inputNack })
    }

    @Test func globalShortcutTapSwallowsLeftShiftZAndXOverridesOtherAppsButPassesRightShiftAndOwnEvents() {
        let tap = GlobalShortcutTap()
        var voiceHits = 0
        var taskHits = 0
        tap.setBindings([
            .init(shortcut: .defaultVoiceToggle) { voiceHits += 1 },
            .init(shortcut: .defaultTaskToggle) { taskHits += 1 },
        ])

        let leftShift = UInt64(0x0002_0000) | Shortcut.deviceLeftShiftMask
        let rightShift = UInt64(0x0002_0000) | Shortcut.deviceRightShiftMask

        // Left Shift + Z keyDown -> swallowed & triggers once; autorepeat swallowed without re-firing; keyUp swallowed.
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 6, rawFlags: leftShift, userData: 0, isAutorepeat: false) == .swallow)
        #expect(voiceHits == 1)
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 6, rawFlags: leftShift, userData: 0, isAutorepeat: true) == .swallow)
        #expect(voiceHits == 1)
        #expect(tap.handleEvent(isKeyDown: false, keyCode: 6, rawFlags: 0, userData: 0, isAutorepeat: false) == .swallow)

        // Left Shift + X keyDown -> swallowed & triggers task toggle once.
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 7, rawFlags: leftShift, userData: 0, isAutorepeat: false) == .swallow)
        #expect(taskHits == 1)
        #expect(tap.handleEvent(isKeyDown: false, keyCode: 7, rawFlags: 0, userData: 0, isAutorepeat: false) == .swallow)

        // Right Shift + Z / X -> passes through so uppercase typing works!
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 6, rawFlags: rightShift, userData: 0, isAutorepeat: false) == .passThrough)
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 7, rawFlags: rightShift, userData: 0, isAutorepeat: false) == .passThrough)
        #expect(voiceHits == 1 && taskHits == 1)

        // StarDive's own synthesized keystrokes -> pass through!
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 6, rawFlags: leftShift, userData: StarDive.eventTag, isAutorepeat: false) == .passThrough)
        #expect(voiceHits == 1)

        // While recording a shortcut in Settings -> pass through, with multi-recorder token safety!
        let tokenA = GlobalShortcutTap.beginRecordingSuspension()
        let tokenB = GlobalShortcutTap.beginRecordingSuspension()
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 6, rawFlags: leftShift, userData: 0, isAutorepeat: false) == .passThrough)
        GlobalShortcutTap.endRecordingSuspension(tokenA)
        // Row B is still recording, so shortcuts must stay suspended until tokenB ends too.
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 6, rawFlags: leftShift, userData: 0, isAutorepeat: false) == .passThrough)
        GlobalShortcutTap.endRecordingSuspension(tokenB)
        #expect(voiceHits == 1)

        // Synchronous preAction fires before async action returns; unmatched keyDown clears stale swallowedKeyCodes.
        var order: [String] = []
        tap.setBindings([
            .init(shortcut: .defaultVoiceToggle, preAction: { order.append("pre") }, action: { order.append("act") }),
        ])
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 6, rawFlags: leftShift, userData: 0, isAutorepeat: false) == .swallow)
        #expect(order == ["pre", "act"])
        // Suppose keyUp was lost to Secure Input; a later normal keyDown(6) without Left Shift clears stale swallow.
        #expect(tap.handleEvent(isKeyDown: true, keyCode: 6, rawFlags: 0, userData: 0, isAutorepeat: false) == .passThrough)
        #expect(tap.handleEvent(isKeyDown: false, keyCode: 6, rawFlags: 0, userData: 0, isAutorepeat: false) == .passThrough)
    }

    @Test func driveModeCapsLockExemptsLeftShiftHoldsPumpUntilReleaseAndIgnoresPostTaskGraceExpiry() async throws {
        let suite = "DecoupleVoicePauseFromTaskTests.capsLockPump.\(UUID().uuidString)"
        let (island, state, client, _, store) = makeOfficialIsland(suite: suite, mode: .drive)
        defer { store.removePersistentDomain(forName: suite); client.close() }
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }
        client.exemptShortcuts = [.defaultVoiceToggle, .defaultTaskToggle]
        client.muteModifierGrace = 0.06

        island.send(.invoke)
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)]))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Working"]))
        island.refresh()
        sent.removeAll()

        let shiftBit = Shortcut.defaultVoiceToggle.cgModifierFlags
        let capsBit: UInt64 = 0x0001_0000
        let leftShiftCapsRaw = shiftBit | capsBit | Shortcut.deviceLeftShiftMask

        // 1. With Caps Lock ON, Left Shift prefix + Z must NOT trigger takeover!
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: nil, userData: 0, time: 1.0, flags: shiftBit | capsBit, rawFlags: leftShiftCapsRaw))
        #expect(!sent.contains { $0.type == EventType.inputNack })

        client.noteExemptShortcutTriggered(modifiersStillHeld: true)
        #expect(client.isExemptModifierHoldActive)

        // 2. Releasing Left Shift while Caps Lock remains ON must release the pump hold without interrupting!
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: nil, userData: 0, time: 1.05, flags: capsBit, rawFlags: capsBit))
        #expect(!client.isExemptModifierHoldActive)
        #expect(!sent.contains { $0.type == EventType.inputNack })

        // 3. If a task finishes cleanly while a grace timer is pending, timer expiry must NOT send a spurious NACK!
        client.handleTakeoverDecision(.interrupt, ObservedInput(
            kind: .flagsChanged, keyCode: nil, userData: 0, time: 2.0, flags: shiftBit, rawFlags: shiftBit | Shortcut.deviceLeftShiftMask))
        client.handle(Envelope(type: EventType.labelUpdated, ts: 2.01, data: ["label": "Listening"]))
        client.handle(Envelope(type: EventType.liveState, ts: 2.02, data: [
            "on": false, "audio_on": false, "task_active": false, "provider": .string(LiveProviders.raixisSkydive)]))
        try await Task.sleep(for: .milliseconds(100))
        #expect(!sent.contains { $0.type == EventType.inputNack })
        #expect(!state.hasActiveTask)
    }

    @Test func silentIdleManualMuteClearsDraftCaptureWhenPendingAudioPauseSettles() {
        let suite = "DecoupleVoicePauseFromTaskTests.silentMuteReset.\(UUID().uuidString)"
        let (island, state, client, _, store) = makeOfficialIsland(suite: suite)
        defer { store.removePersistentDomain(forName: suite); client.close() }

        island.wakeOrToggleVoice()
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)]))
        island.refresh()

        // User was silent and manually mutes -> server emits live.state(on=false, task_active=false)
        // with NO draft transcript, which ClientSession consumes via pendingAudioPauses.
        island.wakeOrToggleVoice()
        client.handle(Envelope(type: EventType.liveState, ts: 2, data: [
            "on": false, "audio_on": false, "task_active": false, "provider": .string(LiveProviders.raixisSkydive)]))
        island.refresh()
        #expect(state.draft.isEmpty)

        // A later non-final user transcript must NOT hijack state.draft or force .typing!
        client.handle(Envelope(type: EventType.liveTranscript, ts: 3, data: [
            "role": "user", "text": "迟到的旧字幕", "final": false]))
        island.refresh()
        #expect(state.draft.isEmpty)
        #expect(island.phase != .typing)
    }

    @Test func idleManualMutePreservesVoiceDraftInInputBoxWithoutSubmitting() {
        let suite = "DecoupleVoicePauseFromTaskTests.idleDraft.\(UUID().uuidString)"
        let (island, state, client, _, store) = makeOfficialIsland(suite: suite)
        defer { store.removePersistentDomain(forName: suite); client.close() }
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }

        // Wake voice with Left Shift + Z from hidden idle state.
        #expect(island.phase == .hidden)
        island.wakeOrToggleVoice()
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)]))
        island.refresh()
        #expect(state.live && island.phase == .listening)
        sent.removeAll()

        // User is idle, manually mutes via Left Shift + Z mid-sentence -> sends live.stop (NO discard before stop).
        island.wakeOrToggleVoice()
        #expect(state.listeningPaused && !state.live)
        #expect(sent.contains { $0.type == EventType.liveStop })
        #expect(!sent.contains { $0.type == EventType.inputAudioEnd })

        // Brain emits non-final user transcript draft right before live.state(on=false).
        client.handle(Envelope(type: EventType.liveTranscript, ts: 2, data: [
            "role": "user", "text": "帮我打开飞书给", "final": false]))
        client.handle(Envelope(type: EventType.liveState, ts: 3, data: [
            "on": false, "audio_on": false, "task_active": false, "provider": .string(LiveProviders.raixisSkydive)]))
        island.refresh()

        // Draft must be visible in the inline input box and NEVER auto-submitted!
        #expect(state.draft == "帮我打开飞书给")
        #expect(island.phase == .typing)
        #expect(!sent.contains { $0.type == EventType.inputTextAppend })
    }

    @Test func sleepAndSilenceTimeoutDiscardAudioWithoutCapturingDraft() {
        let suite = "DecoupleVoicePauseFromTaskTests.nonManualDiscard.\(UUID().uuidString)"
        let (island, state, client, _, store) = makeOfficialIsland(suite: suite)
        defer { store.removePersistentDomain(forName: suite); client.close() }
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }

        island.wakeOrToggleVoice()
        client.handle(Envelope(type: EventType.liveState, ts: 1, data: [
            "on": true, "provider": .string(LiveProviders.raixisSkydive)]))
        island.refresh()
        sent.removeAll()

        // Idle silence timeout must discard buffered audio and ignore any late non-final transcript.
        state.pauseListening(byIdleSilence: true)
        #expect(sent.contains { $0.type == EventType.inputAudioEnd && $0.data["discard"]?.bool == true })
        #expect(sent.contains { $0.type == EventType.liveStop })
        client.handle(Envelope(type: EventType.liveTranscript, ts: 2, data: [
            "role": "user", "text": "不应保留", "final": false]))
        #expect(state.draft.isEmpty)
    }

    @Test func lazyLeftShiftSwallowsFullChordSoChineseIMEDoesNotToggleWhilePreservingSoloShiftAndTyping() {
        let tap = GlobalShortcutTap()
        var voiceHits = 0
        var taskHits = 0
        var lazyStates: [Bool] = []
        var swallowedReleases = 0
        tap.onLazyModifierStateChanged = { lazyStates.append($0) }
        tap.onSwallowedModifierRelease = { swallowedReleases += 1 }
        tap.setBindings([
            .init(shortcut: .defaultVoiceToggle) { voiceHits += 1 },
            .init(shortcut: .defaultTaskToggle) { taskHits += 1 },
        ])

        let shiftBit = UInt64(0x0002_0000)
        let capsBit = UInt64(0x0001_0000)
        let cmdBit = UInt64(0x0010_0000)
        let leftShift = shiftBit | Shortcut.deviceLeftShiftMask
        let rightShift = shiftBit | Shortcut.deviceRightShiftMask

        // 1. Left Shift + X (normal release order): ALL 4 events swallowed -> 0 events reach Chinese IME!
        #expect(tap.processEvent(.flagsChanged(keyCode: 56, rawFlags: leftShift), userData: 0) == .swallow)
        #expect(tap.processEvent(.keyDown(keyCode: 7, rawFlags: leftShift, isAutorepeat: false), userData: 0) == .swallow)
        #expect(tap.processEvent(.keyUp(keyCode: 7), userData: 0) == .swallow)
        #expect(tap.processEvent(.flagsChanged(keyCode: 56, rawFlags: 0), userData: 0) == .swallow)
        #expect(taskHits == 1)
        #expect(lazyStates == [true, false])
        #expect(swallowedReleases == 1)

        // 2. Left Shift + Z (release Left Shift BEFORE releasing Z, with Caps Lock ON): still swallows all 4!
        let leftShiftCaps = leftShift | capsBit
        #expect(tap.processEvent(.flagsChanged(keyCode: 56, rawFlags: leftShiftCaps), userData: 0) == .swallow)
        #expect(tap.processEvent(.keyDown(keyCode: 6, rawFlags: leftShiftCaps, isAutorepeat: false), userData: 0) == .swallow)
        #expect(tap.processEvent(.flagsChanged(keyCode: 56, rawFlags: capsBit), userData: 0) == .swallow)
        #expect(tap.processEvent(.keyUp(keyCode: 6), userData: 0) == .swallow)
        #expect(voiceHits == 1)
        #expect(swallowedReleases == 2)

        // 3. Solo Left Shift tap (no Z/X pressed): replays Left Shift DOWN right before UP so user can still switch 中/英!
        #expect(tap.processEvent(.flagsChanged(keyCode: 56, rawFlags: leftShift), userData: 0) == .swallow)
        #expect(tap.processEvent(.flagsChanged(keyCode: 56, rawFlags: 0), userData: 0) == .flushDeferredThenPassThrough)
        #expect(swallowedReleases == 2)

        // 4. Left Shift + A (unbound uppercase letter): flushes Left Shift DOWN before A, then passes A UP & Shift UP.
        #expect(tap.processEvent(.flagsChanged(keyCode: 56, rawFlags: leftShift), userData: 0) == .swallow)
        #expect(tap.processEvent(.keyDown(keyCode: 0, rawFlags: leftShift, isAutorepeat: false), userData: 0) == .flushDeferredThenPassThrough)
        #expect(tap.processEvent(.keyUp(keyCode: 0), userData: 0) == .passThrough)
        #expect(tap.processEvent(.flagsChanged(keyCode: 56, rawFlags: 0), userData: 0) == .passThrough)

        // 5. Left Shift + Click / Scroll: flushes Left Shift DOWN before mouse/scroll event.
        #expect(tap.processEvent(.flagsChanged(keyCode: 56, rawFlags: leftShift), userData: 0) == .swallow)
        #expect(tap.processEvent(.flushModifier(rawFlags: leftShift), userData: 0) == .flushDeferredThenPassThrough)
        #expect(tap.processEvent(.flagsChanged(keyCode: 56, rawFlags: 0), userData: 0) == .passThrough)

        // 6. Fast typing rollover (unrelated keyUp) & StarDive's own synthetic click must NOT flush deferred Left Shift!
        #expect(tap.processEvent(.flagsChanged(keyCode: 56, rawFlags: leftShift), userData: 0) == .swallow)
        #expect(tap.processEvent(.keyUp(keyCode: 0), userData: 0) == .passThrough)
        #expect(tap.processEvent(.flushModifier(rawFlags: 0), userData: StarDive.eventTag) == .passThrough)
        #expect(tap.processEvent(.keyDown(keyCode: 7, rawFlags: leftShift, isAutorepeat: false), userData: 0) == .swallow)
        #expect(tap.processEvent(.keyUp(keyCode: 7), userData: 0) == .swallow)
        #expect(tap.processEvent(.flagsChanged(keyCode: 56, rawFlags: 0), userData: 0) == .swallow)
        #expect(taskHits == 2 && swallowedReleases == 3)

        // 7. Left Shift + Command (multi-modifier chord): flushes Left Shift DOWN before passing combined flagsChanged.
        #expect(tap.processEvent(.flagsChanged(keyCode: 56, rawFlags: leftShift), userData: 0) == .swallow)
        #expect(tap.processEvent(.flagsChanged(keyCode: 55, rawFlags: leftShift | cmdBit), userData: 0) == .flushDeferredThenPassThrough)

        // 8. Lost Left Shift UP (e.g. Secure Input): subsequent keyDown/mouse without Shift bit discards stale deferred Shift.
        #expect(tap.processEvent(.flagsChanged(keyCode: 56, rawFlags: leftShift), userData: 0) == .swallow)
        #expect(tap.processEvent(.keyDown(keyCode: 0, rawFlags: 0, isAutorepeat: false), userData: 0) == .passThrough)

        // 9. Right Shift is never deferred.
        #expect(tap.processEvent(.flagsChanged(keyCode: 60, rawFlags: rightShift), userData: 0) == .passThrough)

        // 10. When no Left-Shift-only binding is active (e.g. user rebound to ⌥Z), Left Shift is never deferred.
        tap.setBindings([.init(shortcut: Shortcut(keyCode: 6, modifiers: [.option])) {}])
        #expect(tap.processEvent(.flagsChanged(keyCode: 56, rawFlags: leftShift), userData: 0) == .passThrough)
    }

    @Test func clientSessionLazyModifierHoldBlocksPumpAndSwallowedReleaseResumesImmediately() {
        let suite = "DecoupleVoicePauseFromTaskTests.lazyModPump.\(UUID().uuidString)"
        let (_, _, client, _, store) = makeOfficialIsland(suite: suite, mode: .drive)
        defer { store.removePersistentDomain(forName: suite); client.close() }

        #expect(!client.isExemptModifierHoldActive)
        client.noteLazyShortcutModifierHeld(true)
        #expect(client.isExemptModifierHoldActive)
        client.noteExemptShortcutTriggered(modifiersStillHeld: true)
        #expect(client.isExemptModifierHoldActive)
        // Swallowed Left Shift UP clears both lazy hold and awaiting-release hold immediately.
        client.noteExemptModifierReleased()
        #expect(!client.isExemptModifierHoldActive)
    }

    @Test func handleCGEventReplaysSavedLeftShiftCopyBeforeSoloUpAndDiscardsOnSwallowedChord() throws {
        let tap = GlobalShortcutTap()
        var taskHits = 0
        tap.setBindings([.init(shortcut: .defaultTaskToggle) { taskHits += 1 }])

        let leftShift = UInt64(0x0002_0000) | Shortcut.deviceLeftShiftMask
        let makeFlags = { (flags: UInt64) throws -> CGEvent in
            let ev = try #require(CGEvent(keyboardEventSource: nil, virtualKey: 56, keyDown: true))
            ev.type = .flagsChanged
            ev.flags = CGEventFlags(rawValue: flags)
            return ev
        }
        let makeKey = { (code: CGKeyCode, down: Bool, flags: UInt64) throws -> CGEvent in
            let ev = try #require(CGEvent(keyboardEventSource: nil, virtualKey: code, keyDown: down))
            ev.flags = CGEventFlags(rawValue: flags)
            return ev
        }

        // A) Left Shift + X: 0 deferred events replayed, all 4 CGEvent objects swallowed.
        var replayed: [CGEvent] = []
        #expect(tap.handleCGEvent(type: .flagsChanged, event: try makeFlags(leftShift), dispatchAsync: false) { replayed.append($0) } == nil)
        #expect(tap.handleCGEvent(type: .keyDown, event: try makeKey(7, true, leftShift), dispatchAsync: false) { replayed.append($0) } == nil)
        #expect(tap.handleCGEvent(type: .keyUp, event: try makeKey(7, false, leftShift), dispatchAsync: false) { replayed.append($0) } == nil)
        #expect(tap.handleCGEvent(type: .flagsChanged, event: try makeFlags(0), dispatchAsync: false) { replayed.append($0) } == nil)
        #expect(taskHits == 1)
        #expect(replayed.isEmpty)

        // B) Solo Left Shift tap: saved Left Shift DOWN copy is actually replayed before UP passes through!
        #expect(tap.handleCGEvent(type: .flagsChanged, event: try makeFlags(leftShift), dispatchAsync: false) { replayed.append($0) } == nil)
        let forwardedUp = tap.handleCGEvent(type: .flagsChanged, event: try makeFlags(0), dispatchAsync: false) { replayed.append($0) }
        #expect(forwardedUp != nil)
        #expect(replayed.count == 1)
        #expect(replayed[0].type == .flagsChanged)
        #expect(replayed[0].flags.rawValue == leftShift)
    }
}
