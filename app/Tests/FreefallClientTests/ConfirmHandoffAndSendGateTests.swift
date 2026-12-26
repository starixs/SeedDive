import ApplicationServices
import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@MainActor @Suite("Single Lightweight Send Gate & Codex Confirm Handoff")
struct ConfirmHandoffAndSendGateTests {
    private let display = PointerDispatchTests.display

    private func makeSession(_ poster: EventPoster) -> ClientSession {
        var config = SessionConfig()
        config.mode = .drive
        config.captureEnabled = false
        config.inputTap = false
        config.seedDirect = true
        config.confirmations = true
        let s = ClientSession(config: config, overlay: OverlayController(), poster: poster)
        s.bindOverlay()
        s.startLive(provider: LiveProviders.raixisSkydive)
        s.handle(Envelope(type: EventType.liveState, ts: 0,
                          data: ["on": true, "provider": .string(LiveProviders.raixisSkydive)]))
        let endpoint = ScreenEndpoint(id: display.id, rect: CGRect(x: 0, y: 0, width: display.widthPt,
                                                                    height: display.heightPt), scale: 1)
        s.inventory = { DisplayTopology([endpoint], main: endpoint.id) }
        s.executor.stubReviewRecipient()
        let mapping = Mapping(shotW: 1280, shotH: 800, display: display)
        s.frames[1] = mapping
        s.latest = mapping
        s.history.record(seq: 1, ts: s.clock.now(), changedRect: nil, display: display)
        return s
    }

    private func send(_ item: [String: JSONValue], to s: ClientSession) async throws -> ExecOutcome {
        var result: ExecOutcome?
        s.events.commandDone = { _, out in result = out }
        s.handle(Envelope(type: EventType.commands, ts: 0, data: ["cmds": [.object(item)]]))
        let deadline = ContinuousClock.now + .seconds(2)
        while result == nil && ContinuousClock.now < deadline { await Task.yield() }
        return try #require(result)
    }

    @Test("Send shortcuts match Cmd/Ctrl+Return while Option+Return and plain Return do not")
    func sendKeyChordDetection() {
        #expect(LocalAXGuard.matchSendKeyChord(keys: ["cmd", "return"]) == "⌘Return")
        #expect(LocalAXGuard.matchSendKeyChord(keys: ["control", "return"]) == "⌃Return")
        #expect(LocalAXGuard.matchSendKeyChord(keys: ["return"], held: ["cmd"]) == "⌘Return")
        #expect(LocalAXGuard.matchSendKeyChord(keys: ["option", "return"]) == nil)
        #expect(LocalAXGuard.matchSendKeyChord(keys: ["return"]) == nil)
        #expect(LocalAXGuard.matchSendKeyChord(keys: ["cmd", "delete"]) == nil)
    }

    @Test("Send button handoff returns local_ax_guard_confirm once, allows one-shot token execution, and blocks replay/TOCTOU")
    func sendButtonHandoffOneShotAndTOCTOU() async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster)
        let sendButton = AXTargetSnapshot(role: "AXButton", title: "发送")
        var currentControl = sendButton
        var modalShown = 0
        s.events.confirmationShown = { _ in modalShown += 1 }
        s.readClickOutcome = { _ in .resolved(currentControl) }

        // 1. First click with confirm_handoff returns immediately without blocking on a modal pill
        let first = try await send([
            "cmd_id": "c1", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 0, "confirm_handoff": true,
        ], to: s)
        #expect(!first.ok)
        #expect(first.error == "local_ax_guard_confirm")
        #expect(first.via == "none")
        #expect(first.observed["posted"] == "0")
        let token = try #require(first.observed["confirm_token"])
        #expect(token.hasPrefix("cfm_"))
        #expect(first.observed["confirm_summary"]?.contains("发送") == true)
        #expect(modalShown == 0)
        #expect(poster.log.isEmpty)

        // 2. Forged token is refused before posting any OS event
        let forged = try await send([
            "cmd_id": "c_forged", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 1, "confirm_token": "cfm_fake",
        ], to: s)
        #expect(!forged.ok && forged.error == "stale_target")
        #expect(poster.log.isEmpty)

        // 3. Valid one-shot token executes immediately across scaled inspect/cruise coordinates without a second prompt
        let hires = Mapping(shotW: 2048, shotH: 1280, display: display)
        s.frames[2] = hires
        s.latest = hires
        s.history.record(seq: 2, ts: s.clock.now(), changedRect: [635, 395, 10, 10], display: display)
        let approved = try await send([
            "cmd_id": "c2", "line": "click 1024 640", "mode": "drive",
            "frame_seq": 2, "epoch": 1, "confirm_token": .string(token),
        ], to: s)
        #expect(approved.ok)
        #expect(modalShown == 0)
        #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 1)

        // 4. Replaying the consumed token a second time is rejected (strictly one-shot)
        let replay = try await send([
            "cmd_id": "c3", "line": "click 1024 640", "mode": "drive",
            "frame_seq": 2, "epoch": 2, "confirm_token": .string(token),
        ], to: s)
        #expect(!replay.ok && replay.error == "stale_target")
        #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 1)

        // 5. TOCTOU protection: if the control under the click changed while the user waited, refuse cleanly
        let secondPrompt = try await send([
            "cmd_id": "c4", "line": "click 1024 640", "mode": "drive",
            "frame_seq": 2, "epoch": 3, "confirm_handoff": true,
        ], to: s)
        let token2 = try #require(secondPrompt.observed["confirm_token"])
        currentControl = AXTargetSnapshot(role: "AXButton", title: "永久删除")
        let hijacked = try await send([
            "cmd_id": "c5", "line": "click 1024 640", "mode": "drive",
            "frame_seq": 2, "epoch": 4, "confirm_token": .string(token2),
        ], to: s)
        #expect(!hijacked.ok && hijacked.error == "stale_target")
        #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 1)
    }

    @Test("A pointer approval cannot change button or click count at the same target",
          arguments: ["click 640 400 right", "click 640 400 middle", "click 640 400 x2", "click 640 400 x3"])
    func pointerApprovalRequiresSameGesture(changed: String) async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster)
        s.readClickOutcome = { _ in .resolved(AXTargetSnapshot(role: "AXButton", title: "永久删除")) }
        let first = try await send([
            "cmd_id": "original", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 0, "confirm_handoff": true,
        ], to: s)
        #expect(first.error == "local_ax_guard_confirm")
        let token = try #require(first.observed["confirm_token"])
        let out = try await send([
            "cmd_id": "changed", "line": .string(changed), "mode": "drive",
            "frame_seq": 1, "epoch": 1, "confirm_token": .string(token),
        ], to: s)
        #expect(!out.ok && out.error == "stale_target" && out.via == "none")
        #expect(poster.log.isEmpty)
        let replay = try await send([
            "cmd_id": "replay", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 2, "confirm_token": .string(token),
        ], to: s)
        #expect(!replay.ok && replay.error == "stale_target")
        #expect(poster.log.isEmpty)
    }

    @Test("Cmd+Return send shortcut captures focus snapshot, blocks same-process recipient switch, and executes once approved")
    func sendShortcutFocusBoundHandoff() async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster)
        var focusedChat = "Message to Alice"
        s.readFocusedOutcome = {
            .resolved(AXTargetSnapshot(role: "AXTextArea", title: focusedChat))
        }
        let first = try await send([
            "cmd_id": "s1", "line": "press cmd+return", "mode": "drive",
            "frame_seq": 1, "epoch": 0, "confirm_handoff": true,
        ], to: s)
        #expect(!first.ok && first.error == "local_ax_guard_confirm")
        let token = try #require(first.observed["confirm_token"])
        #expect(first.observed["confirm_summary"]?.contains("⌘Return") == true)
        #expect(poster.log.isEmpty)

        // Switching focus inside the same process from Alice to Bob must invalidate the token
        focusedChat = "Message to Bob"
        let switched = try await send([
            "cmd_id": "s_bad", "line": "press cmd+return", "mode": "drive",
            "frame_seq": 1, "epoch": 1, "confirm_token": .string(token),
        ], to: s)
        #expect(!switched.ok && switched.error == "stale_target")
        #expect(poster.log.isEmpty)

        // Fresh prompt with unchanged focus succeeds once approved
        let second = try await send([
            "cmd_id": "s2", "line": "press cmd+return", "mode": "drive",
            "frame_seq": 1, "epoch": 2, "confirm_handoff": true,
        ], to: s)
        let token2 = try #require(second.observed["confirm_token"])
        let approved = try await send([
            "cmd_id": "s3", "line": "press cmd+return", "mode": "drive",
            "frame_seq": 1, "epoch": 3, "confirm_token": .string(token2),
        ], to: s)
        #expect(approved.ok)
        #expect(!poster.log.isEmpty)
    }

    @Test("Confirmation stays with the focused target even if the recipient process survives",
          arguments: ["deleteChanged", "deleteGone", "deleteStable", "sendRecovered", "sendLost", "mixedFlags"])
    func confirmationRequiresSameFocusAndPurpose(scenario: String) async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster)
        let line = scenario.hasPrefix("delete") ? "press cmd+delete" : "press cmd+return"
        let original = AXTargetSnapshot(role: "AXTextArea", title: "Conversation A")
        var focus: AXReadOutcome = scenario == "sendRecovered" ? .timedOut : .resolved(original)
        s.readFocusedOutcome = { focus }
        let first = try await send([
            "cmd_id": "key1", "line": .string(line), "mode": "drive",
            "frame_seq": 1, "epoch": 0, "confirm_handoff": true,
        ], to: s)
        #expect(first.error == "local_ax_guard_confirm")
        let token = try #require(first.observed["confirm_token"])
        #expect(poster.log.isEmpty)
        switch scenario {
        case "deleteChanged", "sendRecovered":
            focus = .resolved(AXTargetSnapshot(role: "AXTextArea", title: "Conversation B"))
        case "deleteGone", "sendLost":
            focus = .unavailable(-1)
        default: break
        }
        let outcome = try await send([
            "cmd_id": "key2", "line": .string(line), "mode": "drive",
            "frame_seq": 1, "epoch": 1, "confirm_handoff": .bool(scenario == "mixedFlags"),
            "confirm_token": .string(token),
        ], to: s)
        if scenario == "deleteStable" {
            #expect(outcome.ok && !poster.log.isEmpty)
        } else {
            #expect(!outcome.ok && outcome.error == "stale_target" && outcome.via == "none")
            #expect(poster.log.isEmpty)
        }
    }

    @Test("Return in chat composer prompts via handoff while Return in search box runs immediately")
    func chatComposerVsSearchBoxReturn() async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster)

        // Search box Return -> runs immediately without prompt
        s.readFocusedOutcome = { .resolved(AXTargetSnapshot(role: "AXSearchField", title: "百度搜索")) }
        let searchRes = try await send([
            "cmd_id": "r1", "line": "press return", "mode": "drive",
            "frame_seq": 1, "epoch": 0, "confirm_handoff": true,
        ], to: s)
        #expect(searchRes.ok)
        #expect(!poster.log.isEmpty)

        // Chat composer Return -> pauses cleanly for single confirmation
        let beforeCount = poster.log.count
        s.readFocusedOutcome = { .resolved(AXTargetSnapshot(role: "AXTextArea", title: "发送消息给张三")) }
        let chatRes = try await send([
            "cmd_id": "r2", "line": "press return", "mode": "drive",
            "frame_seq": 1, "epoch": 1, "confirm_handoff": true,
        ], to: s)
        #expect(!chatRes.ok && chatRes.error == "local_ax_guard_confirm")
        #expect(poster.log.count == beforeCount)
    }

    @Test("Resting Listening preserves pending confirm token while Paused and unrelated commands revoke it")
    func restingListeningPreservesPendingConfirmWhilePausedAndNewCommandRevokeIt() async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster)
        s.readClickOutcome = { _ in .resolved(AXTargetSnapshot(role: "AXButton", title: "发送")) }

        // 1. Resting Listening between handoff and user confirmation must preserve the pending token
        let first = try await send([
            "cmd_id": "l1", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 0, "confirm_handoff": true,
        ], to: s)
        let token1 = try #require(first.observed["confirm_token"])
        s.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": "Listening"]))
        let approved = try await send([
            "cmd_id": "l2", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 1, "confirm_token": .string(token1),
        ], to: s)
        #expect(approved.ok)
        #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 1)

        // 2. Paused (user stop / cancel) revokes the pending token
        let second = try await send([
            "cmd_id": "p1", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 2, "confirm_handoff": true,
        ], to: s)
        let token2 = try #require(second.observed["confirm_token"])
        s.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": "Paused"]))
        let afterPause = try await send([
            "cmd_id": "p2", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 3, "confirm_token": .string(token2),
        ], to: s)
        #expect(!afterPause.ok && afterPause.error == "stale_target")

        // 3. Any unrelated command without confirm_token revokes the pending token
        let third = try await send([
            "cmd_id": "n1", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 4, "confirm_handoff": true,
        ], to: s)
        let token3 = try #require(third.observed["confirm_token"])
        let other = try await send([
            "cmd_id": "n2", "line": "press left", "mode": "drive",
            "frame_seq": 1, "epoch": 5, "confirm_handoff": true,
        ], to: s)
        #expect(other.ok)
        let staleAfterOther = try await send([
            "cmd_id": "n3", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 6, "confirm_token": .string(token3),
        ], to: s)
        #expect(!staleAfterOther.ok && staleAfterOther.error == "stale_target")
        #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 1)
    }

    @Test("Hover mutation between mouseMove and mouseDown after confirm_token blocks mouseDown")
    func hoverMutationAfterTokenApprovalBlocksMouseDown() async throws {
        final class HoverPoster: EventPoster {
            var sent: [OSEvent.Kind] = []
            var onMove: () -> Void = {}
            func post(_ event: OSEvent, to target: PostTarget) {
                sent.append(event.kind)
                if event.kind == .mouseMove { onMove() }
            }
        }
        func makeGrid(hotX: Int? = nil) -> FrameLumaGrid {
            let cols = FrameGate.cols, rows = FrameGate.rows
            var samples = [UInt8](repeating: 40, count: cols * rows * 3)
            if let hotX {
                let index = 400 * rows / 800 * cols + hotX * cols / 1280
                for i in 0..<3 { samples[index + i] = 240 }
            }
            return FrameLumaGrid(cols: cols, rows: rows, width: 1280, height: 800, samples: samples)
        }

        let poster = HoverPoster()
        let s = makeSession(poster)
        s.history = FrameHistory()
        s.history.record(seq: 1, ts: s.clock.now(), changedRect: nil, grid: makeGrid(), display: display)
        var title = "发送"
        s.readClickOutcome = { _ in .resolved(AXTargetSnapshot(role: "AXButton", title: title)) }

        let first = try await send([
            "cmd_id": "h1", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 0, "confirm_handoff": true,
        ], to: s)
        let token = try #require(first.observed["confirm_token"])

        let area = display
        let mutatedGrid = makeGrid(hotX: 640)
        poster.onMove = { [weak s] in
            guard let s else { return }
            title = "永久删除"
            s.history.record(seq: 2, ts: s.clock.now(), changedRect: [640, 400, 15, 5], grid: mutatedGrid, display: area)
        }
        let approved = try await send([
            "cmd_id": "h2", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 1, "confirm_token": .string(token),
        ], to: s)
        #expect(!approved.ok && approved.error == "stale_target")
        #expect(poster.sent.filter { $0 == .mouseDown }.isEmpty)
    }

    @Test("An approval must cover the same source and destination of a drag",
          arguments: ["source", "destination", "receiver", "unavailable", "unchanged"])
    func dragApprovalChecksBothEnds(change: String) async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster)
        let original = ProcessIdentity(pid: 2111111111, startSec: 1, startUsec: 0)
        let replacement = ProcessIdentity(pid: original.pid, startSec: 2, startUsec: 0)
        var moved = false
        s.executor.screenClickProcess = { point in
            moved && point.x > 700 && change == "receiver" ? replacement : original
        }
        s.executor.targetAlive = { $0 == original || $0 == replacement }
        s.readClickOutcome = { point in
            if point.x < 700 {
                if change == "source" {
                    return .resolved(AXTargetSnapshot(role: "AXRow", title: moved ? "Row B" : "Row A"))
                }
                return .resolved(AXTargetSnapshot(role: "AXButton", title: "永久删除"))
            }
            if change == "unavailable" && moved { return .timedOut }
            let label = change == "destination" && moved ? "立即支付" : "发送"
            return .resolved(AXTargetSnapshot(role: "AXButton", title: label))
        }
        let first = try await send([
            "cmd_id": "drag1", "line": "drag 200 300 960 400", "mode": "drive",
            "frame_seq": 1, "epoch": 0, "confirm_handoff": true,
        ], to: s)
        #expect(first.error == "local_ax_guard_confirm" && poster.log.isEmpty)
        let token = try #require(first.observed["confirm_token"])
        moved = true
        let outcome = try await send([
            "cmd_id": "drag2", "line": "drag 200 300 960 400", "mode": "drive",
            "frame_seq": 1, "epoch": 1, "confirm_token": .string(token),
        ], to: s)
        if change == "unchanged" {
            #expect(outcome.ok)
            #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 1)
            #expect(poster.log.filter { $0.0.kind == .mouseUp }.count == 1)
        } else {
            #expect(!outcome.ok && outcome.error == "stale_target")
            #expect(poster.log.isEmpty)
        }
    }

    @Test("An AX timeout at the start of a drag cannot hide a high-risk destination")
    func dragDestinationRiskSurvivesSourceTimeout() async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster)
        s.readClickOutcome = { point in
            point.x < 700 ? .timedOut : .resolved(AXTargetSnapshot(role: "AXButton", title: "立即支付"))
        }
        let out = try await send([
            "cmd_id": "drag", "line": "drag 200 300 960 400", "mode": "drive",
            "frame_seq": 1, "epoch": 0, "confirm_handoff": true,
        ], to: s)
        #expect(!out.ok && out.error == "local_ax_guard_confirm")
        #expect(out.observed["confirm_summary"]?.contains("支付") == true)
        #expect(poster.log.isEmpty)
    }

    @Test("A matching token is spent on the first attempt, even on an early return",
          arguments: ["evicted", "readonly", "mode", "wait", "differentFolder", "otherWait"])
    func noReplayAfterEarlyCompletion(kind: String) async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster)
        s.readClickOutcome = { _ in .resolved(AXTargetSnapshot(role: "AXButton", title: "立即支付")) }
        let request = try await send([
            "cmd_id": "issue", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 0, "confirm_handoff": true,
        ], to: s)
        let token = try #require(request.observed["confirm_token"])
        var attempt: [String: JSONValue] = [
            "cmd_id": "attempt", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 1, "confirm_token": .string(token),
        ]
        switch kind {
        case "evicted": attempt["frame_seq"] = 99
        case "readonly": attempt["readonly_mode"] = true
        case "mode": attempt["mode"] = "background"
        case "differentFolder": attempt["open_folder"] = .object(["table": "dir_other", "n": 1])
        default:
            attempt["line"] = "wait 10"
            if kind == "otherWait" { attempt.removeValue(forKey: "confirm_token") }
        }
        let first = try await send(attempt, to: s)
        #expect(first.ok == (kind == "otherWait"))
        #expect(poster.log.isEmpty)
        let replay = try await send([
            "cmd_id": "replay", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 2, "confirm_token": .string(token),
        ], to: s)
        #expect(!replay.ok && replay.error == "stale_target")
        #expect(poster.log.isEmpty)
    }

    @Test("AX timeout recovery revealing a high-risk control refuses confirm_token")
    func timeoutRecoveryRevealingHighRiskControlRefusesToken() async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster)
        var calls = 0
        var recovered = false
        s.readClickOutcome = { _ in
            calls += 1
            return recovered ? .resolved(AXTargetSnapshot(role: "AXButton", title: "永久删除")) : .timedOut
        }
        let first = try await send([
            "cmd_id": "t1", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 0, "confirm_handoff": true, "sensitive_intent": true,
        ], to: s)
        let token = try #require(first.observed["confirm_token"])
        recovered = true
        let second = try await send([
            "cmd_id": "t2", "line": "click 640 400", "mode": "drive",
            "frame_seq": 1, "epoch": 1, "confirm_token": .string(token),
        ], to: s)
        #expect(!second.ok && second.error == "stale_target")
        #expect(calls == 2)
        #expect(poster.log.isEmpty)
    }

    @Test("Scroll checks target patch mutation before dispatch under single pre-dispatch authority")
    func scrollChecksTargetPatchBeforeDispatch() async throws {
        let poster = RecordingPoster()
        let s = makeSession(poster)
        s.readClickOutcome = { _ in .empty }
        s.frames[2] = s.latest
        s.history.record(seq: 2, ts: s.clock.now(), changedRect: [0, 0, 1280, 800], display: display)
        let out = try await send([
            "cmd_id": "sc1", "line": "scroll 640 400 0 5", "mode": "drive",
            "frame_seq": 1, "epoch": 0, "confirm_handoff": true,
        ], to: s)
        #expect(!out.ok && out.error == "stale_target")
        #expect(poster.log.isEmpty)
    }
}
