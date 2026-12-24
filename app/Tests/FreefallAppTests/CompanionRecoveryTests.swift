import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore
@testable import FreefallApp

/// After a lost connection the companion recovers by itself: it says so in a
/// few words (40 characters at most), the card has the whole reason, it
/// retries on its own and says when it is back or when it gave up. No socket
/// opens here: sessions are never started and the brain never runs.
@MainActor
struct CompanionRecoveryTests {
    /// An app whose brain "fails to start" on every retry, with retries run
    /// at once instead of after their delay.
    func app() -> (AppState, () -> Int, () -> [Double]) {
        let state = onboardingState()
        state.autoStartBrain = true
        state.brainURL = "ws://127.0.0.1:8765/v1/session"
        var starts = 0
        var delays: [Double] = []
        state.ensureBrain = { _, done in
            starts += 1
            done(.failed("The brain could not start."))
        }
        state.scheduleReconnect = { delay, work in
            delays.append(delay)
            work.perform()
        }
        return (state, { starts }, { delays })
    }

    /// A session that is wired like a real one but never started.
    func session(_ state: AppState) -> ClientSession {
        let s = ClientSession(config: SessionConfig())
        state.session = s
        state.wire(s)
        return s
    }

    @Test func aLostConnectionRetriesByItselfThenSaysItGaveUp() {
        let (state, starts, delays) = app()
        let s = session(state)
        state.status = .connected
        state.overlay.model.set(state: .working, text: "Working")

        s.events.disconnected("The network connection was lost.")

        // Every try ran on its own, backing off, and then it stopped.
        #expect(starts() == 5)
        #expect(delays() == [0.5, 1, 2, 4, 8])
        #expect(state.reconnectAttempt == 0)
        // The companion says it plainly and within its limit; the card has the reason.
        #expect(state.overlay.model.state == .error)
        #expect(state.overlay.model.labelText == tr("无法连接运行服务", "Can't reach the desktop service"))
        #expect(state.answerIsProblem)
        #expect(state.answer?.contains(tr("尝试 5 次后", "after 5 tries")) == true)
        if !SeedLanguage.chinese {
            #expect(state.answer?.contains("The brain could not start.") == true)
        }
    }

    @Test func comingBackSaysSo() {
        let (state, _, _) = app()
        state.ensureBrain = { _, _ in }  // the retry is still connecting
        let s = session(state)
        state.status = .connected
        s.events.disconnected("The network connection was lost.")
        #expect(state.reconnectAttempt == 1)
        #expect(state.overlay.model.labelText == tr("连接已断开，正在重连", "Lost the brain. Reconnecting"))
        #expect(state.answer?.contains(tr("正在自动重连", "The network connection was lost.")) == true)

        let back = session(state)  // the retry's session opens
        back.events.connected(SessionCreated(session: "s2"))
        #expect(state.status == .connected && state.reconnectAttempt == 0)
        #expect(state.overlay.model.state == .done && state.overlay.model.labelText == tr("已重新连接", "Back online"))
        #expect(state.answerIsProblem && state.answer?.contains(tr("已重新连接到桌面服务", "connected to the brain again")) == true)
    }

    @Test func aSessionRefusedBeforeItOpenedDoesNotLoop() {
        let (state, starts, _) = app()
        let s = session(state)
        state.status = .connecting  // never connected
        s.events.disconnected("Drive requires Input Monitoring")
        #expect(starts() == 0 && state.reconnectAttempt == 0)
        #expect(state.status == .unreachable("Drive requires Input Monitoring"))
    }

    @Test func aSessionClosedOnPurposeDoesNotRecover() {
        let (state, starts, _) = app()
        let old = session(state)
        state.status = .connected
        _ = session(state)  // replaced (a reconnect for a mode change)
        old.events.disconnected("closed (1000)")
        #expect(starts() == 0 && state.reconnectAttempt == 0 && state.status == .connected)
    }

    @Test func aLongErrorFitsTheCompanionAndTheCardHasItAll() throws {
        let (state, _, _) = app()
        let s = session(state)
        state.showAnswer("The invoice total is 120 EUR.")
        #expect(!state.answerIsProblem)
        let message = "Task failed: ProviderError: HTTP 429 from api.example.com: rate limit reached for requests per minute"
        s.handle(try Envelope(type: EventType.error, ts: 0, data: JSONValue.from(ErrorEvent(code: "task", message: message))))
        #expect(state.answerIsProblem)
        #expect(state.answer?.contains("429") == true)
        #expect(state.answer?.contains(tr("请稍等片刻或切换其他模型。", "Wait a minute or pick another model.")) == true)
        // A short error is all on the companion: the answer stays.
        state.showAnswer("The invoice total is 120 EUR.")
        s.handle(try Envelope(type: EventType.error, ts: 0, data: JSONValue.from(ErrorEvent(code: "audio_empty", message: "No audio: hold the talk keys"))))
        #expect(state.answer == "The invoice total is 120 EUR." && !state.answerIsProblem)
    }
}

extension CompanionRecoveryTests {
    @Test func unverifiedFolderAndVoiceSubmissionDoNotPinTheIsland() throws {
        let (state, _, _) = app()
        let s = session(state)
        let message = "Task ended without verification: Could not verify the folder transition after the gesture."
        for code in ["unverified", "voice_task"] {
            let error = ErrorEvent(code: code, message: code == "voice_task" ? "本次请求未提交，请核对当前任务。" : message)
            try s.handle(Envelope(type: EventType.error, ts: 0, data: JSONValue.from(error)))
            #expect(!state.answerIsProblem)
            #expect(state.overlay.model.labelText.contains(code == "voice_task" ? "请求" : "文件夹"))
        }
        for message in ["No new screen frame after the input.", "No visible navigation after the input.",
                        "No new evidence of navigation while waiting."] {
            s.events.error(ErrorEvent(code: "unverified", message: message))
            #expect(!state.answerIsProblem && state.overlay.model.labelText.contains("画面"))
        }
        s.events.error(ErrorEvent(code: "stopped", message: "Task stopped: command failed or denied"))
        #expect(!state.answerIsProblem && state.overlay.model.labelText.contains("已停止"))
        state.showProblem("请检查录屏权限。", pane: .privacy)
        s.events.error(ErrorEvent(code: "voice_task", message: "本次请求未提交。"))
        #expect(state.answerIsProblem && state.answer == "请检查录屏权限。")
    }
}

extension CompanionRecoveryTests {
    @Test func localizedDirectoryFeedbackExpiresWithoutUserAction() async throws {
        let (state, _, _) = app()
        let s = session(state)
        let message = "Task ended without verification: Could not verify the folder transition after the gesture."
        try s.handle(Envelope(type: EventType.error, ts: 0,
                              data: JSONValue.from(ErrorEvent(code: "unverified", message: message))))
        #expect(state.overlay.model.labelText == "已发出双击，暂时无法确认文件夹是否打开。")
        let deadline = ContinuousClock.now + .seconds(6)
        while state.overlay.model.state == .error && ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(50))
        }
        #expect(state.overlay.model.state != .error)
        #expect(!state.answerIsProblem && state.answer == nil)
    }
}

extension CompanionRecoveryTests {
    @Test func directoryChoicesReachOnlyTheLocalIslandOnce() {
        let (state, _, _) = app()
        state.onboarded = true
        state.status = .connected
        let s = session(state)
        let island = IslandSession(state: state)
        let hint = "可以说「打开北区里的归档文件夹」或「打开南区里的归档文件夹」。"
        let generic = "找到多个匹配项，请指出要操作的窗口或文件夹。"
        var ordinary = [String]()
        s.events.say = { ordinary.append($0) }
        state.brainSession = "fixture"
        state.taskUpdated(TaskUpdated(taskID: "1", state: "active", title: "打开归档文件夹", origin: "user"))
        s.directoryHint = hint
        s.say(generic)
        state.taskUpdated(TaskUpdated(taskID: "1", state: "done", title: "打开归档文件夹", origin: "user", needsInput: true))
        island.refresh()
        #expect(state.answer == hint)
        #expect(island.phase == .reply)
        #expect(ordinary.isEmpty)
        s.say(generic)
        #expect(ordinary == [generic])
        s.directoryHint = hint
        s.say("其他回答")
        s.say(generic)
        #expect(ordinary == [generic, "其他回答", generic])
        let near = "有读音相近的文件夹「归档」，请确认名称。"
        s.directoryHint = near
        s.say("没有找到匹配的可见文件夹，请确认名称并显示目录列表。")
        #expect(state.answer == near)
        #expect(!ordinary.contains(near))
        _ = session(state)
        s.directoryHint = hint
        s.say(generic)
        #expect(state.answer == near)
    }
}
