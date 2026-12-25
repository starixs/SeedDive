import Foundation
import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

@Test func historyApprovalSurvivesWithoutCommandOrView() throws {
    var tasks: [TaskRecord] = []
    let update = TaskUpdated(taskID: "1", state: "active", title: "Fill form")
    TaskBook.update(update, session: "a", mode: "drive", in: &tasks)
    let request = ConfirmRequest(confirmID: "request", cmdID: "c1", summary: #"type "private-input" (text field)"#, countdown: 10)
    let decision = try #require(HistoryDecision(request, session: "a", tasks: tasks))
    #expect(tasks[0].approvals == nil)
    #expect(!decision.resolve(false, session: "a", tasks: &tasks))
    #expect(tasks[0].approvals == nil)
    #expect(decision.resolve(true, session: "a", tasks: &tasks))
    TaskBook.update(update, session: "a", mode: "drive", in: &tasks)
    let encoded = try JSONEncoder().encode(tasks)
    #expect(!String(decoding: encoded, as: UTF8.self).contains("private-input"))
    let restored = try JSONDecoder().decode([TaskRecord].self, from: encoded)
    #expect(restored[0].approvals?.map(\.action) == [.type])
    #expect(restored[0].steps.isEmpty)
    TaskBook.update(update, session: "b", mode: "drive", in: &tasks)
    #expect(!decision.resolve(true, session: "b", tasks: &tasks))
    #expect(tasks[0].approvals == nil)
}

@Test func historyOnlyAttributesObservedAppsAndKeepsInputsOutOfResults() throws {
    let command = WireCommand(cmdID: "c", line: #"open "Requested""#)
    let observation = ["opened_app": "Observed", "value": "private-input"]
    let opened = Step.executed(command, ExecOutcome(ok: true, via: "workspace", observed: observation))
    #expect(opened.applicationName == "Observed")
    #expect(Step.executed(command, ExecOutcome(ok: false, via: "workspace", observed: observation)).applicationName == nil)
    #expect(Step.executed(command, ExecOutcome(ok: true, via: "noop", observed: observation)).applicationName == nil)
    #expect(Step.executed(command, ExecOutcome(ok: true, via: "workspace")).applicationName == nil)
    let typed = Step.executed(WireCommand(cmdID: "d", line: #"type #1 "private-input""#),
                              ExecOutcome(ok: true, via: "ax-value", observed: observation))
    let reply = Step.executed(WireCommand(cmdID: "e", line: #"done "Saved sk-1234567890""#), ExecOutcome(ok: true, via: "noop"))
    let task = TaskRecord(id: "1", title: "Form", state: "done", started: Date(), mode: "drive", steps: [opened, typed, reply])
    let json = String(decoding: try JSONEncoder().encode(task), as: UTF8.self)
    #expect(!json.contains("private-input"))
    #expect(!json.contains("Requested"))
    #expect(!json.contains("sk-1234567890"))
    #expect(task.historyResult == "Saved [redacted]")
    #expect(HistoryView.filter([task], matching: "observed") == [task])
    #expect(HistoryView.filter([task], matching: "saved") == [task])
}

@Test func historyLegacyWaitHasNoApprovalOrApplication() throws {
    let data = #"{"id":"1","title":"Old","state":"done","started":100,"mode":"guide","notes":[],"steps":[{"id":"c","line":"click 1 2","text":"Clicked","status":"waiting","ok":true,"via":"","waitedMs":3000}]}"#
    let task = try JSONDecoder().decode(TaskRecord.self, from: Data(data.utf8))
    #expect(task.approvals == nil)
    #expect(task.historyApps.isEmpty)
    #expect(task.historyResult.isEmpty)
}

@Test func historyNamesOnlyExplicitKnownControls() {
    #expect(HistoryAction(line: #"press #12 (button "Send")"#) == .sendButton)
    #expect(HistoryAction(line: #"click #2 (button "删除")"#) == .deleteButton)
    #expect(HistoryAction(line: #"type "Send" (button "Send")"#) == .type)
    #expect(HistoryAction(line: #"press #12 (button "Send report to someone")"#) == .button)
}

@Test func historyLaunchRemovesOldTypedValuesBeforeNextSave() throws {
    let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    defer { try? FileManager.default.removeItem(at: url) }
    let old = Step(id: "c", line: #"type "private-input""#, text: "Typed private-input", status: .done, act: 32)
    let task = TaskRecord(id: "1", title: "Form", state: "done", started: Date(), mode: "drive", steps: [old])
    try JSONEncoder().encode([task]).write(to: url)
    let loaded = HistoryStore(url: url).loadForLaunch()
    #expect(loaded.first?.steps.first?.act == 32)
    let json = String(decoding: try JSONEncoder().encode(loaded), as: UTF8.self)
    #expect(!json.contains("private-input"))
}

@Test func onlySuccessfulAnswerMarksBecomeHistoryResults() {
    let answer = WireCommand(cmdID: "a", line: #"answer "Visible reply""#)
    let label = WireCommand(cmdID: "b", line: #"label 4 5 "Private area""#)
    #expect(Step.executed(answer, ExecOutcome(ok: true, via: "overlay")).result == "Visible reply")
    #expect(Step.executed(answer, ExecOutcome(ok: false, via: "overlay")).result == nil)
    #expect(Step.executed(label, ExecOutcome(ok: true, via: "overlay")).result == nil)
}

@Test func historyDistinguishesFailedStepsWithoutSavingTheFailureLabel() throws {
    let command = WireCommand(cmdID: "c", line: "click 11 22")
    let ran = Step.executed(command, ExecOutcome(ok: true, via: "pid-events"))
    let failed = Step.executed(command, ExecOutcome(ok: false, via: "none"))
    #expect(ran.displayText == tr("点击", "Click"))
    #expect(failed.displayText == tr("失败 · 点击", "Failed · Click"))
    #expect(failed.text == ran.text)
    #expect(!failed.displayText.contains("11"))
    let encoded = try JSONEncoder().encode(failed)
    #expect(!String(decoding: encoded, as: UTF8.self).contains(failed.displayText))
    let restored = try JSONDecoder().decode(Step.self, from: encoded)
    #expect(restored.displayText == failed.displayText)
}

@Test func historyFailedStepsUseOnlyKnownActions() throws {
    let old = #"{"id":"c","line":"type \"fixture-value\"","text":"Typed fixture-value","status":"failed","ok":false,"via":"none"}"#
    let restored = try JSONDecoder().decode(Step.self, from: Data(old.utf8))
    #expect(restored.displayText == tr("失败 · 输入文字", "Failed · Enter text"))

    let send = Step(id: "s", line: "sendButton", text: "Press Send", status: .failed, ok: false)
    #expect(send.displayText == tr("失败 · 点击「发送」", "Failed · Press Send"))
    let waiting = Step(id: "w", line: "click", text: "Waiting", status: .waiting)
    #expect(waiting.displayText == waiting.text)
}
