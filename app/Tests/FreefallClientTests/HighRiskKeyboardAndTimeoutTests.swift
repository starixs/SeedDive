import ApplicationServices
import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite("High-Risk Keyboard Safety Gate & AX Timeout Fail-Closed (Lane B Step 3 · G8)")
struct HighRiskKeyboardAndTimeoutTests {
    @Test("All destructive delete key chords are detected with accurate labels")
    func destructiveKeyChordMatrix() {
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["cmd", "delete"]) == "⌘Delete")
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["cmd", "backspace"]) == "⌘Delete")
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["cmd", "shift", "delete"]) == "⌘⇧Delete")
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["cmd", "option", "delete"]) == "⌘⌥Delete")
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["cmd", "option", "shift", "delete"]) == "⌘⌥⇧Delete")
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["cmd", "option", "shift", "forwarddelete"]) == "⌘⌥⇧Delete")
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["shift", "forwarddelete"]) == "⇧ForwardDelete")
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["delete"], held: ["cmd", "shift"]) == "⌘⇧Delete")

        // Ordinary editing keys must not false-trigger
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["delete"]) == nil)
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["backspace"]) == nil)
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["option", "delete"]) == nil)
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["cmd", "z"]) == nil)
        #expect(LocalAXGuard.matchRiskKeyChord(keys: ["cmd", "s"]) == nil)
    }

    @Test("Return/Enter submit detects destructive dialog defaultButton even when focus is on a non-button control")
    func returnSubmitDetectsDestructiveDefaultButton() {
        // Focus is on a confirmation text box inside a sheet whose default button is "永久删除"
        let confirmField = AXTargetSnapshot(
            role: "AXTextField",
            title: "项目名",
            value: "my-repo",
            dialog: "",
            defaultButton: "永久删除"
        )
        #expect(LocalAXGuard.matchRiskKeyword(in: confirmField, forReturnSubmit: true) == "删除")
        // Ordinary click on that text field itself does not prompt when dialog text is empty
        #expect(LocalAXGuard.matchRiskKeyword(in: confirmField, forReturnSubmit: false) == nil)

        // macOS NSAlert trap: focus ring on "取消" button while defaultButton is "删除"
        // Pressing Return fires defaultButton ("删除"), whereas clicking "取消" backs out safely!
        let cancelFocusedInDeleteAlert = AXTargetSnapshot(
            role: "AXButton",
            title: "取消",
            dialog: "确认删除这个项目？",
            defaultButton: "删除"
        )
        #expect(LocalAXGuard.matchRiskKeyword(in: cancelFocusedInDeleteAlert, forReturnSubmit: true) == "删除")
        #expect(LocalAXGuard.matchRiskKeyword(in: cancelFocusedInDeleteAlert, forReturnSubmit: false) == nil)

        // Normal editor outside any destructive dialog -> 0 false positives on Return
        let normalEditor = AXTargetSnapshot(
            role: "AXTextArea",
            title: "备忘录",
            value: "明天记得付款和删除草稿",
            dialog: "",
            defaultButton: ""
        )
        #expect(LocalAXGuard.matchRiskKeyword(in: normalEditor, forReturnSubmit: true) == nil)
        #expect(LocalAXGuard.matchRiskKeyword(in: normalEditor, forReturnSubmit: false) == nil)
    }

    @Test("LocalAXGuard.reviewOutcome fails closed on AX timeout and unavailable errors")
    func reviewOutcomeFailClosedOnAXTimeout() {
        var requests: [ClickPacingRequest] = []
        let guardCheck = LocalAXGuard(
            countdownSeconds: 3.0,
            prompt: { req in
                requests.append(req)
                return .cancelled("manual_required")
            }
        )
        // Clean empty canvas -> proceed without prompt
        #expect(guardCheck.reviewOutcome(.empty, point: CGPoint(x: 10, y: 10), verb: "click") == .proceed)
        #expect(requests.isEmpty)

        // 50 ms AX timeout -> fails closed into ClickPacing prompt
        let timeoutDecision = guardCheck.reviewOutcome(.timedOut, point: CGPoint(x: 50, y: 60), verb: "click")
        #expect(timeoutDecision == .cancelled("manual_required"))
        #expect(requests.last?.matchedKeyword == "ax_timeout")

        // AX API disabled / unavailable -> fails closed into ClickPacing prompt
        let unavailDecision = guardCheck.reviewOutcome(.unavailable(AXError.apiDisabled.rawValue),
                                                       point: CGPoint(x: 50, y: 60), verb: "press",
                                                       forReturnSubmit: true)
        #expect(unavailDecision == .cancelled("manual_required"))
        #expect(requests.last?.matchedKeyword.hasPrefix("ax_unavailable") == true)

        // AXError classification distinguishes timeout vs benign empty vs unavailable
        #expect(LocalAXGuard.classifyAXError(.cannotComplete) == .timedOut)
        #expect(LocalAXGuard.classifyAXError(.noValue) == .empty)
        #expect(LocalAXGuard.classifyAXError(.attributeUnsupported) == .empty)
        #expect(LocalAXGuard.classifyAXError(.apiDisabled) == .unavailable(AXError.apiDisabled.rawValue))
    }

    @MainActor @Test("ClientSession fails closed on 50ms AX timeout for clicks and Return keys, blocking voice bypass")
    func sessionAXTimeoutFailClosedAndVoiceBypassBlocked() async {
        // 1) Interactive session: AX timeout triggers manual-only countdown; voice cannot bypass; click denial posts 0 events.
        for kind in ["click_deny", "click_approve", "return_deny", "return_voice_bypass_blocked", "headless_timeout"] {
            var config = SessionConfig()
            config.mode = .drive
            config.driveConsent = true
            config.captureEnabled = false
            config.inputTap = false
            let poster = RecordingPoster()
            let overlay = kind == "headless_timeout" ? nil : OverlayController()
            var now = 0.0
            overlay?.model.clock = { now }
            overlay?.model.injectedReason = { nil }
            let session = ClientSession(config: config, overlay: overlay, poster: poster)
            session.bindOverlay()
            session.startLive(provider: LiveProviders.raixisSkydive)
            session.handle(Envelope(type: EventType.liveState, ts: 0,
                                    data: ["on": true, "provider": .string(LiveProviders.raixisSkydive)]))
            let map = Mapping(shotW: 1000, shotH: 1000, display: PointerDispatchTests.display)
            session.latest = map
            session.frames[1] = map
            session.history.record(seq: 1, ts: 0.1, changedRect: nil, captured: 0.1)

            session.readClickOutcome = { _ in .timedOut }
            session.readFocusedOutcome = { .timedOut }

            var shown = 0
            var outcome: ExecOutcome?
            session.events.commandDone = { _, out in outcome = out }
            session.events.confirmationShown = { _ in
                shown += 1
                DispatchQueue.main.async {
                    now = 1.0
                    guard let model = overlay?.model else { return }
                    if kind == "return_voice_bypass_blocked" {
                        // Voice approval MUST be rejected (manualOnly == true)
                        model.answerConfirm(true, source: .voice)
                        #expect(model.confirm != nil, "Voice approval must never bypass Gate 4 AX timeout prompt")
                        model.answerConfirm(false, source: .click)
                    } else if kind == "click_approve" {
                        model.answerConfirm(true, source: .click)
                    } else {
                        model.answerConfirm(false, source: .click)
                    }
                }
            }

            let line = kind.hasPrefix("click") || kind == "headless_timeout" ? "click 300 300" : "press return"
            session.handle(Envelope(type: EventType.commands, ts: 0.2, data: [
                "cmds": [[
                    "cmd_id": .string("ax_to_\(kind)"),
                    "line": .string(line),
                    "mode": "drive",
                    "frame_seq": 1,
                    "frame_ts": 0.1,
                    "epoch": 0,
                ]]
            ]))
            let deadline = ContinuousClock.now + .seconds(3)
            while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }
            #expect(!session.inputUnfinished)

            if kind == "headless_timeout" {
                #expect(shown == 0)
                #expect(outcome?.ok == false && outcome?.error == "local_ax_guard_timeout")
                #expect(poster.log.isEmpty)
            } else if kind == "click_approve" {
                #expect(shown == 1)
                #expect(outcome?.ok == true)
                #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 1)
            } else {
                #expect(shown == 1)
                #expect(outcome?.ok == false && outcome?.error == "local_ax_guard_timeout")
                #expect(poster.log.isEmpty)
            }
        }
    }

    @MainActor @Test("High-risk dialog Return submit and destructive chords block voice bypass while normal editors have 0 false positives")
    func sessionHighRiskReturnDefaultButtonAndNormalEditorZeroFalsePositives() async {
        struct Case {
            let id: String
            let line: String
            let focused: AXTargetSnapshot?
            let expectsPrompt: Bool
            let approveClick: Bool
        }
        let cases: [Case] = [
            Case(id: "dialog_default_delete_deny", line: "press return",
                 focused: AXTargetSnapshot(role: "AXTextField", title: "输入名称", value: "prod-db", defaultButton: "永久删除"),
                 expectsPrompt: true, approveClick: false),
            Case(id: "dialog_default_pay_approve", line: "type ok\n",
                 focused: AXTargetSnapshot(role: "AXTextField", title: "备注", value: "", defaultButton: "确认支付"),
                 expectsPrompt: true, approveClick: true),
            Case(id: "chord_empty_trash_deny", line: "press cmd+option+shift+delete",
                 focused: AXTargetSnapshot(role: "AXOutline", title: "Finder"),
                 expectsPrompt: true, approveClick: false),
            Case(id: "normal_editor_return_safe", line: "press return",
                 focused: AXTargetSnapshot(role: "AXTextArea", title: "Notes", value: "请帮我删除并支付"),
                 expectsPrompt: false, approveClick: false),
            Case(id: "normal_search_enter_safe", line: "type invoice\n",
                 focused: AXTargetSnapshot(role: "AXSearchField", title: "搜索", value: ""),
                 expectsPrompt: false, approveClick: false),
        ]

        for tc in cases {
            var config = SessionConfig()
            config.mode = .drive
            config.driveConsent = true
            config.captureEnabled = false
            config.inputTap = false
            let poster = RecordingPoster()
            let overlay = OverlayController()
            var now = 0.0
            overlay.model.clock = { now }
            overlay.model.injectedReason = { nil }
            let session = ClientSession(config: config, overlay: overlay, poster: poster)
            session.bindOverlay()
            session.startLive(provider: LiveProviders.raixisSkydive)
            session.handle(Envelope(type: EventType.liveState, ts: 0,
                                    data: ["on": true, "provider": .string(LiveProviders.raixisSkydive)]))
            let map = Mapping(shotW: 1000, shotH: 1000, display: PointerDispatchTests.display)
            session.latest = map
            session.frames[1] = map
            session.history.record(seq: 1, ts: 0.1, changedRect: nil, captured: 0.1)
            session.readFocusedOutcome = { tc.focused.map(AXReadOutcome.resolved) ?? .empty }

            var shown = 0
            session.events.confirmationShown = { _ in
                shown += 1
                DispatchQueue.main.async {
                    now = 1.0
                    // Attempt voice bypass first -> must stay open!
                    overlay.model.answerConfirm(true, source: .voice)
                    #expect(overlay.model.confirm != nil, "Voice bypass must be blocked for \(tc.id)")
                    overlay.model.answerConfirm(tc.approveClick, source: .click)
                }
            }
            session.handle(Envelope(type: EventType.commands, ts: 0.2, data: [
                "cmds": [[
                    "cmd_id": .string(tc.id),
                    "line": .string(tc.line),
                    "mode": "drive",
                    "frame_seq": 1,
                    "frame_ts": 0.1,
                    "epoch": 0,
                ]]
            ]))
            let deadline = ContinuousClock.now + .seconds(3)
            while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }
            #expect(!session.inputUnfinished)
            #expect(shown == (tc.expectsPrompt ? 1 : 0), "Unexpected prompt count for \(tc.id)")
            let expectsInput = !tc.expectsPrompt || tc.approveClick
            #expect(!poster.log.isEmpty == expectsInput, "Unexpected OS event posting for \(tc.id)")
        }
    }
}
