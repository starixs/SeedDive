import AppKit
import Foundation
@testable import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

@MainActor
struct ContinuityTests {
    @Test func choosingTargetAppAutomaticallyResumesPendingRequest() {
        let state = onboardingState()
        state.quietSessions = true
        state.captureMode = .app
        state.privateApp = ""
        state.draft = "把标题改成周报"
        var openedPanes: [SettingsView.Pane] = []
        state.showSettings = { openedPanes.append($0) }
        state.ensureBrain = { _, _ in }  // hold connect in .connecting so pendingText stays inspectable

        state.ask(state.draft)

        #expect(openedPanes == [.privacy])
        #expect(state.awaitingTargetRequest?.text == "把标题改成周报")
        #expect(state.draft.isEmpty)
        #expect(state.answerIsProblem && state.problemPane == .privacy)

        // Picking the target app resumes the request into pendingText and clears the privacy banner.
        state.privateApp = "Notes"

        #expect(state.awaitingTargetRequest == nil)
        #expect(state.pendingText.map(\.text) == ["把标题改成周报"])
        #expect(!state.answerIsProblem)
    }

    @Test func switchingToFullScreenRestoresDraftInsteadOfAutoRunning() {
        let state = onboardingState()
        state.quietSessions = true
        state.captureMode = .app
        state.privateApp = ""
        state.draft = "发给团队"
        state.showSettings = { _ in }

        state.ask(state.draft)
        #expect(state.awaitingTargetRequest?.text == "发给团队")
        #expect(state.draft.isEmpty)

        // Widening scope to entire screen must restore draft safely instead of auto-sending.
        state.captureMode = .screen
        #expect(state.awaitingTargetRequest == nil)
        #expect(state.pendingText.isEmpty)
        #expect(state.draft == "发给团队")
    }

    @Test func failedOrStoppedTaskSupportsOneClickRetryUntilCleared() {
        let state = onboardingState()
        state.quietSessions = true
        state.status = .connected
        let session = ClientSession(config: SessionConfig())
        state.session = session
        state.wire(session)
        state.brainSession = "s1"

        // Simulate an active user task that stops unexpectedly (timeout/error).
        state.taskUpdated(TaskUpdated(taskID: "1", state: "active", title: "导出 PDF", notes: nil, origin: "user"))
        state.taskUpdated(TaskUpdated(taskID: "1", state: "stopped", title: "导出 PDF", notes: ["Timed out"], origin: "user"))

        #expect(state.lastFailedRequest == "导出 PDF")
        #expect(state.canRetryLastRequest)

        // Explicit stop clears the retry target so it cannot be triggered accidentally.
        state.stop()
        #expect(state.lastFailedRequest == nil)
        #expect(!state.canRetryLastRequest)

        // failPending records the unsent user request for one-click retry once back online.
        state.pendingText = [PendingText(text: "整理会议纪要")]
        state.failPending("Connection dropped")
        #expect(state.lastFailedRequest == "整理会议纪要")
    }

    @Test func questionReplySuppressesIslandAutoDismissTimeout() {
        _ = NSApplication.shared
        let state = onboardingState()
        state.onboarded = true
        state.status = .connected
        state.brainSession = "s1"
        let island = IslandSession(state: state)

        // Active task ends with needs_input=true -> turnProgress == .question
        state.taskUpdated(TaskUpdated(taskID: "1", state: "active", title: "发送邮件", notes: nil, origin: "user"))
        state.taskUpdated(TaskUpdated(taskID: "1", state: "done", title: "发送邮件", notes: ["发给哪一位？"], origin: "user", needsInput: true))
        state.showAnswer("发给哪一位？")
        island.refresh()

        #expect(island.phase == .reply)
        #expect(state.turnProgress == .question)
        #expect(island.isTimeoutSuppressed)

        // Ordinary completed reply does not suppress timeout.
        state.taskUpdated(TaskUpdated(taskID: "2", state: "active", title: "查看日程", notes: nil, origin: "user"))
        state.taskUpdated(TaskUpdated(taskID: "2", state: "done", title: "查看日程", notes: ["今天有两场会"], origin: "user", needsInput: false))
        state.showAnswer("今天有两场会")
        island.refresh()

        #expect(island.phase == .reply)
        #expect(state.turnProgress == .done)
        #expect(!island.isTimeoutSuppressed)
    }

    @Test func appStateMemoryAddAndRemoveUpdatesContext() throws {
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("stardive-app-memory-\(UUID().uuidString)")
            .appendingPathComponent("mem")
        defer { try? FileManager.default.removeItem(at: dir.deletingLastPathComponent()) }
        let store = MemoryStore(directory: dir)
        let state = AppState(store: UserDefaults(suiteName: "com.starixs.StarDive.test.\(UUID().uuidString)")!, memory: store)
        state.companion.memoryEnabled = true

        #expect(state.addMemoryPreference("记住我用飞书"))
        #expect(state.memoryContext.contains("我用飞书"))

        let id = try #require(state.memory.contents.preferences.first?.id)
        state.removeMemoryPreference(id: id)
        #expect(state.memoryContext.isEmpty)
    }
}
