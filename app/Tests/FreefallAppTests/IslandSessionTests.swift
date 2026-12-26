import AppKit
@testable import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

@MainActor
@Test func aReplyBecomesAnEditableDraftOnlyWhenTheFieldIsEmpty() {
    let state = onboardingState()
    state.answer = "修改前\n第二行"
    state.useReplyAsDraft()
    #expect(state.draft == "修改前\n第二行")
    state.answer = "另一个回答"
    state.useReplyAsDraft()
    #expect(state.draft == "修改前\n第二行")
    state.draft = ""
    state.answerIsProblem = true
    state.useReplyAsDraft()
    #expect(state.draft.isEmpty && state.pendingText.isEmpty && state.session == nil)
}

@MainActor
@Test func takingBackControlDropsPendingInputButPreservesTheDraftAndHistory() {
    let state = onboardingState()
    state.quietSessions = true
    state.mode = .background
    state.draft = "继续写"
    state.live = true
    state.wantsLive = true
    state.pendingText = ["不要继续"]
    var earlier = TaskRecord(id: "1", title: "完成", state: "done", started: Date(), mode: "background")
    earlier.steps = [Step(id: "1", line: "old", text: "历史步骤", status: .waiting)]
    state.tasks = [earlier]
    #expect(state.canStop)
    #expect(!state.waitingForDecision)
    state.takeBackControl()
    #expect(!state.live && !state.wantsLive && state.pendingText.isEmpty)
    #expect(state.mode == .background)
    #expect(state.draft == "继续写" && state.tasks == [earlier])
}

@MainActor
@Test func declineOnlyAppliesToTheDisplayedRequestAndKeepsTheDraft() throws {
    let state = onboardingState()
    let model = state.overlay.model
    var declined: [String] = []
    model.onConfirm = { id, approved in
        #expect(!approved)
        declined.append(id)
    }
    state.draft = "待修改"
    model.requestConfirm(id: "first", summary: "First", countdown: 10)
    let stale = try #require(state.pendingDecision)
    #expect(state.waitingForDecision && state.pendingDecision == stale)
    model.requestConfirm(id: "second", summary: "Second", countdown: 10)
    let current = try #require(state.pendingDecision)
    state.decline(stale)
    #expect(declined.isEmpty && model.confirm == current)
    state.decline(current)
    state.decline(current)
    #expect(declined == ["second"] && state.pendingDecision == nil)
    #expect(state.draft == "待修改" && state.pendingText.isEmpty)
}

@Test func activityShowsThePendingDecisionEvenWhenThePlanIsLong() {
    var task = TaskRecord(id: "id", title: "", state: "active", started: Date(), mode: "background")
    task.steps = (0..<15).map { Step(id: String($0), line: "", text: "", status: .todo) }
    for index in [0, 1, 7, 14] {
        task.steps[index].status = .waiting
        #expect(task.visibleActivitySteps.count == 4)
        #expect(task.visibleActivitySteps.contains(task.steps[index]))
        task.steps[index].status = .done
    }
    task.state = "done"
    #expect(task.visibleActivitySteps == task.steps.suffix(4))
    task.steps = []
    #expect(task.visibleActivitySteps.isEmpty)
}

@MainActor
@Test func islandRequiresTheLiveDecisionEvenWhenTextLooksLikeAButton() throws {
    _ = NSApplication.shared
    let state = onboardingState()
    state.tasks = []
    state.onboarded = true
    state.status = .connected
    let island = IslandSession(state: state)
    let model = state.overlay.model
    state.showAnswer("允许本次")
    island.refresh()
    #expect(island.phase == .reply && island.content?.canDecide == false)
    state.draft = "继续写"
    island.send(.edit)
    model.requestConfirm(id: "a", summary: "First", countdown: 5)
    island.refresh()
    #expect(island.phase == .approval && island.content?.canDecide == true)
    let first = try #require(state.pendingDecision)
    island.send(.dismiss)
    #expect(island.phase == .approval)
    island.send(.beginSpeech)
    #expect(!state.listening && model.confirm != nil)
    state.approve(first, source: .program)
    #expect(model.confirm != nil)
    model.requestConfirm(id: "b", summary: "Second", countdown: 5)
    state.approve(first, source: .click)
    #expect(model.confirm?.id == "b")
    state.decline(try #require(model.confirm))
    island.refresh()
    #expect(island.phase == .typing && state.draft == "继续写")
}

@MainActor
@Test func nonContinuousInvocationRestoresTheUnsentDraft() {
    _ = NSApplication.shared
    let state = onboardingState()
    state.status = .connected
    state.tasks = []
    state.onboarded = true
    state.mode = .background
    let client = ClientSession(config: SessionConfig())
    state.session = client
    state.wire(client)
    let before = state.consent
    let island = IslandSession(state: state)
    #expect(island.phase == .hidden)
    island.invite()
    #expect(island.phase == .invitation)
    island.send(.invoke)
    island.send(.edit)
    state.draft = "未发"
    island.send(.dismiss)
    #expect(island.phase == .hidden)
    island.send(.invoke)
    #expect(island.phase == .typing && state.draft == "未发")
    #expect(client.connection.sentEvents == 0 && state.mode == .background && state.consent == before)
    island.send(.dismiss)
    client.events.overlayMark(OverlayMark(kind: "answer", label: "可选中的正文"))
    island.refresh()
    #expect(island.phase == .reply && island.content == .text("可选中的正文"))
    state.session = nil
    client.events.overlayMark(OverlayMark(kind: "answer", label: "过期回复"))
    #expect(state.answer == "可选中的正文")
}

@MainActor
@Test func liveIslandKeepsReadingOnScreenAndConfirmationInPlace() throws {
    _ = NSApplication.shared
    let state = onboardingState()
    state.status = .connected
    state.tasks = []
    state.onboarded = true
    state.overlay.islandMode = true
    let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
    state.session = client
    state.wire(client)
    state.countdown = 4
    #expect(client.confirmCountdown == 4)
    state.live = true
    state.liveReady = true
    state.micBars = 1
    let island = IslandSession(state: state)
    let store = state.overlay.drawing.store
    client.events.say("先看左上角")
    island.refresh()
    #expect(store.items.last?.spec.text == "先看左上角" && island.phase == .listening)
    state.tasks = [TaskRecord(id: "outline", title: "总结", state: "active", started: Date(), mode: "drive")]
    let written = "## 概要\n1. 重点"
    let card = DrawItem(spec: DrawSpec(shape: .answer, text: written),
                        place: DrawPlacement(rect: .zero), start: BuddyModel.now)
    try store.add(card)
    client.events.overlayMark(OverlayMark(kind: "answer", label: written))
    client.events.say("已经总结好了")
    #expect(store.items.last?.id == card.id && store.items.last?.spec.text == written)
    state.tasks = []
    island.refresh()
    #expect(state.answer == nil && island.phase == .listening && store.items.count == 1)
    client.confirm(ConfirmRequest(confirmID: "review", cmdID: "send", summary: "Send?", countdown: 60))
    island.refresh()
    let c = try #require(state.pendingDecision)
    #expect(island.phase == .approval && c.total == 30)
    state.overlay.model.advance(pointer: .zero, now: c.start + 4.1)
    #expect(state.pendingDecision != nil && store.items.last?.id == card.id)
    state.overlay.model.advance(pointer: .zero, now: c.start + 30.1)
    #expect(state.pendingDecision == nil && store.items.last?.id == card.id)
    state.tasks = [TaskRecord(id: "next", title: "下一问", state: "active", started: Date(), mode: "drive")]
    client.events.say("第二个问题的回答")
    #expect(store.items.count == 1 && store.items.last?.spec.text == "第二个问题的回答")
    state.live = false
    #expect(client.confirmCountdown == 4 && state.countdown == 4)
    store.setPaused(true)
    client.events.say("后备回答")
    #expect(state.answer == "后备回答")
}

@MainActor
@Test func anIdleStartupAndStaleWaitingRecordDoNotOpenTheIsland() {
    let state = onboardingState()
    state.onboarded = true
    state.status = .connected
    let island = IslandSession(state: state)
    var past = TaskRecord(id: "old", title: "past", state: "interrupted", started: Date(), mode: "drive")
    past.steps = [Step(id: "1", line: "", text: "", status: .waiting)]
    state.tasks = [past]
    island.refresh()
    #expect(island.phase == .hidden && island.content == nil)
    state.label = .waiting
    island.refresh()
    #expect(island.phase == .working && island.content?.canDecide != true)
    state.label = .idle
    state.live = true
    island.refresh()
    island.send(.dismiss)
    #expect(island.phase == .listening && !state.listening)
    island.send(.stop)
    #expect(state.live && island.phase == .listening)
    island.toggleLive()
    #expect(!state.live)
}


@MainActor
@Test func stopDeclinesThePendingActionAndIgnoresAStaleAllow() throws {
    let state = onboardingState()
    state.onboarded = true
    state.status = .connected
    let model = state.overlay.model
    var responses: [Bool] = []
    // Other executors in the test process can be posting input concurrently.
    let input = InjectedInput()
    var time = BuddyModel.now - 1
    input.clock = { time }
    model.clock = { time }
    model.injectedReason = { input.posting ? "StarDive was posting input" : nil }
    model.onConfirm = { _, approved in responses.append(approved) }
    let scene = IslandSession(state: state)
    state.draft = "还没有发的内容"
    model.requestConfirm(id: "a", summary: "First", countdown: 10)
    scene.refresh()
    let first = try #require(state.pendingDecision)
    scene.send(.stop)
    scene.refresh()
    #expect(responses == [false] && scene.phase == .hidden)
    #expect(state.draft == "还没有发的内容" && state.pendingDecision == nil)
    time += 0.1
    model.requestConfirm(id: "a", summary: "Replacement", countdown: 10)
    let second = try #require(state.pendingDecision)
    state.approve(second, source: .accessibility)
    #expect(responses == [false])
    time += BuddyModel.approveSettle + 0.01
    state.approve(first, source: .accessibility)
    state.approve(second, source: .program)
    #expect(responses == [false])
    input.begin()
    state.approve(second, source: .accessibility)
    input.end()
    #expect(responses == [false])
    time += InjectedInput.grace + 0.01
    state.approve(second, source: .accessibility)
    state.approve(second, source: .accessibility)
    #expect(responses == [false, true])
}

@MainActor
@Test func deniedMicrophoneStillOffersKeyboardWithoutSendingAnything() {
    let state = onboardingState()
    state.onboarded = true
    state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .denied) }
    state.recordReadiness = { _ in }
    let scene = IslandSession(state: state)
    scene.send(.beginSpeech)
    #expect(scene.phase == .problem && !state.listening)
    scene.send(.edit)
    #expect(scene.phase == .typing && state.pendingText.isEmpty && state.session == nil)
}

private final class TestIslandInput: IslandInputSource {
    var receive: ((IslandInput) -> Void)?
    var stopped = false
    func start(deliver: @escaping (IslandInput) -> Void) { receive = deliver }
    func stop() { stopped = true }
}

@MainActor
@Test func detachedInputCannotWakeTheIsland() async throws {
    let state = onboardingState()
    state.onboarded = true
    let scene = IslandSession(state: state)
    let device = TestIslandInput()
    scene.attach(device)
    device.receive?(.invoke)
    scene.attach(nil)
    try await Task.sleep(for: .milliseconds(20))
    #expect(device.stopped && scene.phase == .hidden)
    scene.attach(device)
    device.receive?(.edit)
    try await Task.sleep(for: .milliseconds(20))
    #expect(scene.phase == .typing)
}

@MainActor
@Test(arguments: [false, true])
func aFailedRequestRespectsEditsEvenWhenTheUserClearedTheField(timeout: Bool) {
    let state = onboardingState()
    state.quietSessions = true
    state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .denied) }
    state.recordReadiness = { _ in }
    if timeout { state.provider = Doubao.name }
    state.status = .connecting
    func fail() {
        if timeout { state.expirePending(state.pendingTicket) }
        else { state.failPending("unavailable") }
    }

    state.draft = "first"
    state.ask(state.draft)
    #expect(state.pendingText == ["first"])
    state.draft = "another request"
    state.draft = ""
    fail()
    #expect(state.draft.isEmpty && state.pendingText.isEmpty)

    let original = "  新请求\n"
    state.draft = original
    state.ask(state.draft)
    #expect(state.pendingText.first?.text == "新请求")
    fail()
    #expect(state.draft == original && state.pendingText.isEmpty)

    state.draft = ""
    state.ask("history title", replay: true)
    fail()
    #expect(state.draft.isEmpty && state.pendingText.isEmpty)
}

@MainActor
@Test func refusedConnectionRestoresTheDraftEvenWhenFailureIsSynchronous() {
    let state = onboardingState()
    state.onboarded = true
    state.quietSessions = true
    state.recordReadiness = { _ in }
    state.brainURL = "not a web socket"
    let island = IslandSession(state: state)
    island.send(.edit)
    state.draft = "请保留这条指令"
    island.submit()
    #expect(state.pendingText.isEmpty && state.session == nil)
    #expect(state.draft == "请保留这条指令")
    #expect(island.phase == .problem && state.answerIsProblem)
    island.send(.dismiss)
    island.send(.invoke)
    #expect(island.phase == .problem)
    island.send(.edit)
    #expect(island.phase == .typing)
    state.pendingText = ["older"]
    state.failPending("connection lost")
    #expect(state.draft == "请保留这条指令")
}

@MainActor
@Test func keyboardFocusIsRequestedExplicitlyAndNeverGrantsPermission() {
    let state = onboardingState()
    state.onboarded = true
    let island = IslandSession(state: state)
    var focus = 0
    island.focusDecision = { focus += 1 }
    state.overlay.model.requestConfirm(id: "focus", summary: "Decide", countdown: 10)
    island.refresh()
    #expect(focus == 0 && island.phase == .approval)
    island.send(.edit)
    #expect(focus == 1 && state.pendingDecision != nil)
    island.send(.stop)
    state.showAnswer("A result")
    island.refresh()
    island.send(.dismiss)
    island.send(.invoke)
    #expect(island.phase == .ready)
}

@Test func readingRevisionsNeverCrossTasksOrGoBackwards() {
    let last = IslandRevision(taskID: "A", revision: 4, document: "v4")
    #expect(!last.supersedes(nil, for: "B"))
    #expect(!last.supersedes(last, for: "A"))
    #expect(!IslandRevision(taskID: "A", revision: 2, document: "late").supersedes(last, for: "A"))
    #expect(IslandRevision(taskID: "A", revision: 5, document: "new").supersedes(last, for: "A"))
}

@MainActor
@Test func directionalBiasPreviewsChoiceWithoutGrantingPermission() {
    let state = onboardingState()
    state.onboarded = true
    var answers: [Bool] = []
    state.overlay.model.onConfirm = { _, ok in answers.append(ok) }
    let island = IslandSession(state: state)
    island.send(.biasRight)
    #expect(island.decisionBias == .none)
    state.overlay.model.requestConfirm(id: "g1", summary: "Send message?", countdown: 10)
    island.refresh()
    #expect(island.phase == .approval && island.decisionBias == .none)
    island.send(.biasRight)
    #expect(island.decisionBias == .allow && answers.isEmpty && state.pendingDecision != nil)
    island.send(.biasLeft)
    #expect(island.decisionBias == .decline && answers.isEmpty && state.pendingDecision != nil)
    island.send(.clearBias)
    #expect(island.decisionBias == .none)
    island.send(.biasRight)
    state.overlay.model.answerConfirm(false)
    island.refresh()
    #expect(island.decisionBias == .none && answers == [false])
}

@MainActor
@Test func nonQuestionAnswerClearsQuestionPhaseAndOptions() {
    _ = NSApplication.shared
    let state = onboardingState()
    state.onboarded = true
    state.quietSessions = true
    state.status = .connected
    state.provider = Doubao.name
    state.skydiveForArk = true
    state.consent.accept(state.recipients(includeLive: true))
    state.live = true
    state.liveReady = true
    let client = ClientSession(config: SessionConfig(), overlay: state.overlay)
    var sent: [Envelope] = []
    client.connection.sentTap = { sent.append($0) }
    state.session = client
    state.wire(client)
    let island = IslandSession(state: state)

    state.showAnswer("要点击含「发送」的控件吗？", question: true, options: ["允许本次", "取消"])
    island.refresh()
    #expect(island.phase == .reply && state.turnProgress == .question)
    #expect(state.questionOptions == ["允许本次", "取消"])

    state.showAnswer("已取消该操作。")
    island.refresh()
    #expect(island.phase == .reply && state.turnProgress == .idle)
    #expect(state.questionOptions.isEmpty)

    state.chooseQuestionOption("允许本次")
    #expect(sent.filter { $0.type == EventType.inputTextAppend }.isEmpty)
}
