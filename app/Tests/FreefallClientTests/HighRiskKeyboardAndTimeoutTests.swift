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

        // Normal editor outside any destructive dialog -> 0 false positives on Return,
        // even if an enclosing non-dialog window happens to expose a defaultButton.
        let normalEditor = AXTargetSnapshot(
            role: "AXTextArea",
            title: "备忘录",
            value: "明天记得付款和删除草稿",
            dialog: "",
            defaultButton: "删除"
        )
        #expect(LocalAXGuard.matchRiskKeyword(in: normalEditor, forReturnSubmit: true) == nil)
        #expect(LocalAXGuard.matchRiskKeyword(in: normalEditor, forReturnSubmit: false) == nil)
    }

    @Test("LocalAXGuard.reviewOutcome proceeds on ordinary AX timeout and fails closed only on sensitive intent or high-risk dialog")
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

        // Ordinary non-sensitive click/key with AX timeout or unavailable -> proceed without blocking
        #expect(guardCheck.reviewOutcome(.timedOut, point: CGPoint(x: 50, y: 60), verb: "click") == .proceed)
        #expect(guardCheck.reviewOutcome(.unavailable(AXError.apiDisabled.rawValue),
                                         point: CGPoint(x: 50, y: 60), verb: "press",
                                         forReturnSubmit: true) == .proceed)
        #expect(requests.isEmpty)

        // Sensitive intent + 50 ms AX timeout -> fails closed into ClickPacing prompt
        let timeoutDecision = guardCheck.reviewOutcome(.timedOut, point: CGPoint(x: 50, y: 60), verb: "click",
                                                       sensitiveIntent: true)
        #expect(timeoutDecision == .cancelled("manual_required"))
        #expect(requests.last?.matchedKeyword == "ax_timeout")

        // Identified high-risk dialog + AX unavailable -> fails closed into ClickPacing prompt
        let unavailDecision = guardCheck.reviewOutcome(.unavailable(AXError.apiDisabled.rawValue),
                                                       point: CGPoint(x: 50, y: 60), verb: "press",
                                                       forReturnSubmit: true, hasHighRiskDialog: true)
        #expect(unavailDecision == .cancelled("manual_required"))
        #expect(requests.last?.matchedKeyword.hasPrefix("ax_unavailable") == true)

        // AXError classification uses elapsed IPC duration:
        // instantaneous (< 35ms) .cannotComplete / .failure -> .empty (not a timeout!),
        // slow (>= 35ms) .cannotComplete -> .timedOut, .apiDisabled -> .unavailable.
        #expect(LocalAXGuard.classifyAXError(.cannotComplete, elapsedNanos: 1_000_000) == .empty)
        #expect(LocalAXGuard.classifyAXError(.cannotComplete, elapsedNanos: 34_999_999) == .empty)
        #expect(LocalAXGuard.classifyAXError(.cannotComplete, elapsedNanos: 35_000_000) == .timedOut)
        #expect(LocalAXGuard.classifyAXError(.cannotComplete, elapsedNanos: 50_000_000) == .timedOut)
        #expect(LocalAXGuard.classifyAXError(.failure, elapsedNanos: 500_000) == .empty)
        #expect(LocalAXGuard.classifyAXError(.noValue, elapsedNanos: 50_000_000) == .empty)
        #expect(LocalAXGuard.classifyAXError(.attributeUnsupported, elapsedNanos: 50_000_000) == .empty)
        #expect(LocalAXGuard.classifyAXError(.apiDisabled, elapsedNanos: 500_000) == .unavailable(AXError.apiDisabled.rawValue))
    }

    @MainActor @Test("ClientSession lets ordinary AX timeouts proceed while failing closed on sensitive intent or high-risk dialogs")
    func sessionAXTimeoutFailClosedAndVoiceBypassBlocked() async {
        for kind in [
            "ordinary_click_timeout",
            "ordinary_return_timeout",
            "sensitive_click_deny",
            "sensitive_click_approve",
            "sensitive_click_unavailable_copy",
            "sensitive_return_voice_bypass_blocked",
            "dialog_click_timeout_deny",
            "headless_sensitive_timeout",
        ] {
            var config = SessionConfig()
            config.mode = .drive
            config.captureEnabled = false
            config.inputTap = false
            let poster = RecordingPoster()
            let overlay = kind == "headless_sensitive_timeout" ? nil : OverlayController()
            var now = 0.0
            overlay?.model.clock = { now }
            overlay?.model.injectedReason = { nil }
            let session = ClientSession(config: config, overlay: overlay, poster: poster)
            session.executor.stubReviewRecipient()
            session.bindOverlay()
            session.startLive(provider: LiveProviders.raixisSkydive)
            session.handle(Envelope(type: EventType.liveState, ts: 0,
                                    data: ["on": true, "provider": .string(LiveProviders.raixisSkydive)]))
            let map = Mapping(shotW: 1000, shotH: 1000, display: PointerDispatchTests.display)
            session.latest = map
            session.frames[1] = map
            session.history.record(seq: 1, ts: 0.1, changedRect: nil, captured: 0.1)

            var clickReadCount = 0
            session.readClickOutcome = { _ in
                clickReadCount += 1
                if kind == "sensitive_click_unavailable_copy" {
                    return .unavailable(AXError.apiDisabled.rawValue)
                }
                return .timedOut
            }
            session.readFocusedOutcome = { .timedOut }
            if kind == "dialog_click_timeout_deny" {
                session.lastFocus = (role: "AXButton", title: "确定", context: "确认删除这个项目？")
            }

            var shown = 0
            var shownSummary = ""
            var outcome: ExecOutcome?
            session.events.commandDone = { _, out in outcome = out }
            session.events.confirmationShown = { req in
                shown += 1
                shownSummary = req.summary
                DispatchQueue.main.async {
                    now = 1.0
                    guard let model = overlay?.model else { return }
                    if kind == "sensitive_return_voice_bypass_blocked" {
                        // Voice approval MUST be rejected (manualOnly == true)
                        model.answerConfirm(true, source: .voice)
                        #expect(model.confirm != nil, "Voice approval must never bypass Gate 4 AX timeout prompt")
                        model.answerConfirm(false, source: .click)
                    } else if kind == "sensitive_click_approve" {
                        model.answerConfirm(true, source: .click)
                    } else {
                        model.answerConfirm(false, source: .click)
                    }
                }
            }

            let isClick = kind.contains("click") || kind == "headless_sensitive_timeout"
            let line = isClick ? "click 300 300" : "press return"
            var wireCmd: [String: JSONValue] = [
                "cmd_id": .string("ax_to_\(kind)"),
                "line": .string(line),
                "mode": "drive",
                "frame_seq": 1,
                "frame_ts": 0.1,
                "epoch": 0,
            ]
            if kind.contains("sensitive") {
                wireCmd["sensitive_intent"] = true
            }
            session.handle(Envelope(type: EventType.commands, ts: 0.2, data: [
                "cmds": [.object(wireCmd)]
            ]))
            let deadline = ContinuousClock.now + .seconds(3)
            while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }
            #expect(!session.inputUnfinished)

            if kind.hasPrefix("ordinary_") {
                #expect(shown == 0, "Ordinary non-sensitive \(kind) must not block on AX timeout")
                #expect(outcome?.ok == true)
                #expect(!poster.log.isEmpty)
            } else if kind == "headless_sensitive_timeout" {
                #expect(shown == 0)
                #expect(outcome?.ok == false && outcome?.error == "local_ax_guard_timeout")
                #expect(poster.log.isEmpty)
            } else if kind == "sensitive_click_approve" {
                #expect(shown == 1)
                #expect(shownSummary.contains("50") || shownSummary.contains("timed out") || shownSummary.contains("超时"))
                #expect(clickReadCount == 1, "Approving a timeout prompt must not trigger a redundant second 50ms AX read")
                #expect(outcome?.ok == true)
                #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 1)
            } else if kind == "sensitive_click_unavailable_copy" {
                #expect(shown == 1)
                #expect(!shownSummary.contains("50ms") && !shownSummary.contains("50 ms") && !shownSummary.contains("超时") && !shownSummary.contains("timed out"),
                        "AX unavailable prompt must not reuse timeout copy: \(shownSummary)")
                #expect(outcome?.ok == false && outcome?.error == "local_ax_guard_cancelled")
                #expect(poster.log.isEmpty)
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
            config.captureEnabled = false
            config.inputTap = false
            let poster = RecordingPoster()
            let overlay = OverlayController()
            var now = 0.0
            overlay.model.clock = { now }
            overlay.model.injectedReason = { nil }
            let session = ClientSession(config: config, overlay: overlay, poster: poster)
            session.executor.stubReviewRecipient()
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

extension HighRiskKeyboardAndTimeoutTests {
    @Test(arguments: ["AXApplication", "AXWindow", "AXScrollArea", "AXGroup", "AXSplitGroup", "AXWebArea"])
    func backgroundCoarseHitFindsOnlyTheButtonAtTheClick(_ role: String) {
        let frame = CGRect(x: 0, y: 0, width: 200, height: 100)
        let target = CGRect(x: 40, y: 20, width: 80, height: 40)
        let labels = ["", "", "保存草稿", "立即支付"]
        var reads = 0
        let hit = LocalAXGuard.refineHit(0, at: CGPoint(x: 75, y: 30), timeLeft: { true },
            inspect: { index in
                reads += 1
                switch index {
                case 0: return (role, role == "AXApplication" ? nil : frame)
                case 1: return ("AXGroup", frame)
                case 2: return ("AXButton", CGRect(x: 0, y: 0, width: 20, height: 20))
                default: return ("AXButton", target)
                }
            }, children: { index, _, _ in index == 0 ? [1] : [2, 3] })
        #expect(hit == 3)
        #expect(reads == 4)
        let snap = AXTargetSnapshot(role: "AXButton", title: labels[hit ?? 0])
        #expect(LocalAXGuard.matchRiskKeyword(in: snap) != nil)
    }

    @Test func backgroundHitNeverWalksALeafOrExceedsItsBudget() {
        let point = CGPoint(x: 5, y: 5)
        let frame = CGRect(x: 0, y: 0, width: 80, height: 80)
        var calls = 0
        let leaf = LocalAXGuard.refineHit(7, at: point, timeLeft: { true },
            inspect: { _ in ("AXButton", frame) }, children: { _, _, _ in calls += 1; return [] })
        #expect(leaf == 7 && calls == 0)
        let expired = LocalAXGuard.refineHit(1, at: point, timeLeft: { calls == 0 },
            inspect: { _ in calls += 1; return ("AXWindow", frame) },
            children: { _, _, _ in Issue.record("Read after deadline"); return [] })
        #expect(expired == nil && calls == 1)
        var nodes = 0
        let cycled = LocalAXGuard.refineHit(0, at: point, timeLeft: { true },
            inspect: { _ in nodes += 1; return ("AXGroup", frame) }, children: { _, _, _ in [0] })
        #expect(cycled == nil && nodes <= 7)
        var limit = 0
        let wide = LocalAXGuard.refineHit(0, at: point, timeLeft: { true },
            inspect: { _ in ("AXGroup", frame) },
            children: { _, _, maximum in limit = maximum; return Array(1...maximum) })
        #expect(wide == nil && limit <= 48)
    }

    @Test func fallbackReadsReuseBudgetAndNeverReadEditableValues() {
        var remaining = 2, reads = 0
        _ = AXNode.readAttributes(["role", "title", "description"], copyMultiple: { _ in
            reads += 1
            return nil
        }, copySingle: { _ in reads += 1; return nil }, beforeRead: {
            defer { remaining -= 1 }
            return remaining > 0
        })
        #expect(reads == 2)
        for role in ["", "AXTextArea", "AXTextField", "AXSearchField", "AXComboBox"] {
            let value = LocalAXGuard.reviewValue(role: role, subrole: "AXSecureTextField") {
                Issue.record("Read an editable value")
                return "hidden"
            }
            #expect(value.isEmpty)
        }
        #expect(LocalAXGuard.reviewValue(role: "AXStaticText", subrole: "") { "删除" } == "删除")
    }

    @Test func returnChecksTheDefaultButtonExemptionIndependentlyOfFocus() {
        let safe = AXTargetSnapshot(role: "AXButton", title: "取消", defaultButton: "Cancel payment")
        #expect(LocalAXGuard.matchRiskKeyword(in: safe, safePhrases: ["取消", "cancel payment"],
                                             forReturnSubmit: true) == nil)
        let generic = AXTargetSnapshot(role: "AXButton", title: "取消", dialog: "永久删除项目？", defaultButton: "确定")
        #expect(LocalAXGuard.matchRiskKeyword(in: generic, forReturnSubmit: true) != nil)
        #expect(LocalAXGuard.matchRiskKeyword(in: generic) == nil)
    }

    @Test("LocalAXGuard never sets a messaging timeout on AXUIElementCreateSystemWide and routes through app-level elements")
    func systemWideTimeoutNeverMutatedAndRoutesThroughAppElement() {
        // 1. `prepare` explicitly refuses AXNode.systemWide so global process-wide AX timeout is never poisoned.
        let futureDeadline = DispatchTime.now().uptimeNanoseconds &+ 50_000_000
        #expect(!LocalAXGuard.prepare(AXNode.systemWide, until: futureDeadline))

        // 2. `systemAXReadOutcome` routes through the window-owning app element when a PID is found.
        var appCalls: [(pid_t, CGPoint)] = []
        var fallbackCalls = 0
        let hitSnap = AXTargetSnapshot(role: "AXButton", title: "保存草稿")
        let appRouted = LocalAXGuard.systemAXReadOutcome(
            at: CGPoint(x: 120, y: 240),
            deadline: futureDeadline,
            isTrusted: { true },
            pidAtPoint: { _ in 4242 },
            appRead: { pid, pt in
                appCalls.append((pid, pt))
                return .resolved(hitSnap)
            },
            fallbackSystemRead: { _, _ in
                fallbackCalls += 1
                return .empty
            }
        )
        #expect(appRouted == .resolved(hitSnap))
        #expect(appCalls.count == 1 && appCalls[0].0 == 4242 && appCalls[0].1 == CGPoint(x: 120, y: 240))
        #expect(fallbackCalls == 0)

        // Untrusted process fails closed immediately without invoking readers.
        let untrustedClick = LocalAXGuard.systemAXReadOutcome(
            at: CGPoint(x: 10, y: 10),
            deadline: futureDeadline,
            isTrusted: { false },
            pidAtPoint: { _ in 4242 },
            appRead: { _, _ in Issue.record("must not read when untrusted"); return .empty },
            fallbackSystemRead: { _, _ in Issue.record("must not fallback when untrusted"); return .empty }
        )
        #expect(untrustedClick == .unavailable(AXError.apiDisabled.rawValue))

        // When no window PID matches (e.g. Desktop icons), falls back cleanly without setting systemWide timeout.
        let fallbackOutcome = LocalAXGuard.systemAXReadOutcome(
            at: CGPoint(x: 5, y: 5),
            deadline: futureDeadline,
            isTrusted: { true },
            pidAtPoint: { _ in nil },
            appRead: { _, _ in Issue.record("must not call appRead without PID"); return .empty },
            fallbackSystemRead: { _, _ in
                fallbackCalls += 1
                return .empty
            }
        )
        #expect(fallbackOutcome == .empty && fallbackCalls == 1)

        // 3. `systemFocusedOutcome` reads through frontmost app PID rather than mutating systemWide timeout.
        var focusedPIDs: [pid_t] = []
        let focusSnap = AXTargetSnapshot(role: "AXButton", title: "立即支付")
        #expect(LocalAXGuard.systemFocusedOutcome(
            frontmostPID: { 7777 },
            appFocused: { pid in focusedPIDs.append(pid); return .resolved(focusSnap) },
            isTrusted: { true }
        ) == .resolved(focusSnap))
        #expect(focusedPIDs == [7777])
        #expect(LocalAXGuard.systemFocusedOutcome(frontmostPID: { nil }, appFocused: { _ in .empty }, isTrusted: { true }) == .empty)
        #expect(LocalAXGuard.systemFocusedOutcome(frontmostPID: { 7777 }, appFocused: { _ in .empty }, isTrusted: { false })
            == .unavailable(AXError.apiDisabled.rawValue))

        // 4. `BoundedProbe` enforces a 50 ms deadline without setting global timeout and rejects overlap while stalled.
        let probe = LocalAXGuard.BoundedProbe()
        let fastDeadline = DispatchTime.now().uptimeNanoseconds &+ 50_000_000
        #expect(probe.run(deadlineNanos: fastDeadline) { .resolved(hitSnap) } == .resolved(hitSnap))

        let release = DispatchSemaphore(value: 0)
        let entered = DispatchSemaphore(value: 0)
        let t0 = DispatchTime.now().uptimeNanoseconds
        let stalledOutcome = probe.run(deadlineNanos: t0 &+ 50_000_000) {
            entered.signal()
            _ = release.wait(timeout: .now() + 2.0)
            return .resolved(hitSnap)
        }
        let elapsedMs = Double(DispatchTime.now().uptimeNanoseconds &- t0) / 1e6
        #expect(stalledOutcome == .timedOut)
        #expect(elapsedMs < 1000.0, "BoundedProbe must time out well before the 2s stall (took \(elapsedMs)ms)")
        _ = entered.wait(timeout: .now() + 0.5)
        // While the stalled probe is still running, another caller immediately gets .timedOut without piling up threads.
        #expect(probe.run(deadlineNanos: DispatchTime.now().uptimeNanoseconds &+ 50_000_000) {
            Issue.record("must not start overlapping probe while busy")
            return .empty
        } == .timedOut)
        release.signal()
        // After the stalled probe finishes, BoundedProbe accepts subsequent work cleanly.
        var recovered = false
        let recoverDeadline = Date().addingTimeInterval(1.0)
        while Date() < recoverDeadline {
            if probe.run(deadlineNanos: DispatchTime.now().uptimeNanoseconds &+ 50_000_000, work: { .resolved(hitSnap) }) == .resolved(hitSnap) {
                recovered = true
                break
            }
            Thread.sleep(forTimeInterval: 0.01)
        }
        #expect(recovered)
    }
}
