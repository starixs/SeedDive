import Foundation
import Testing
@testable import FreefallClient
import FreefallCore

@Suite struct SingleWindowTests {
    private let target = ProcessIdentity(pid: 2147483647, startSec: 5, startUsec: 1)

    @Test func decodeNeverTreatsNullAsAnOrdinaryKey() throws {
        func decode(_ value: String) throws -> WireCommand {
            try JSONDecoder().decode(WireCommand.self, from: Data("""
                {"cmd_id":"1","mode":"background","line":"press down","frame_seq":1,"single_window":\(value)}
                """.utf8))
        }
        #expect(try decode("true").single_window == true)
        #expect(throws: DecodingError.self) { try decode("null") }
        #expect(throws: DecodingError.self) { try decode("1") }
    }

    @MainActor @Test func windowsClickCannotBecomeAnOrdinaryMacClick() async {
        let session = ClientSession(config: SessionConfig())
        #expect(!session.capabilities.contains("input.private_click"))
        var result: ExecOutcome?
        session.events.commandDone = { _, outcome in result = outcome }
        session.handle(Envelope(type: EventType.commands, ts: 1, data: [
            "cmds": [["cmd_id": "guard", "mode": "background", "line": "click 12 8",
                      "seq": 1, "frame_seq": 1, "private_click_seq": 2]]
        ]))
        await PointerDispatchTests().waitUntil { result != nil }
        #expect(result?.error == "stale_target")
        #expect(session.executor.postedCount == 0)
        let nullGuard = Data(#"{"cmd_id":"guard","line":"click 12 8","private_click_seq":null}"#.utf8)
        #expect(throws: DecodingError.self) { try JSONDecoder().decode(WireCommand.self, from: nullGuard) }
    }

    @MainActor @Test func negotiatedOnlyForPrivateBackground() {
        var config = SessionConfig()
        func enabled() -> Bool { ClientSession(config: config).capabilities.contains("input.single_window") }
        config.targetApp = "Fixture"
        config.captureMode = .screen
        #expect(!enabled())
        config.captureMode = .app
        for mode in InputMode.allCases {
            config.mode = mode
            #expect(enabled() == (mode == .background))
        }
        config.mode = .background
        config.captureEnabled = false
        #expect(!enabled())
        config.captureEnabled = true
        config.targetApp = nil
        #expect(!enabled())
    }

    @Test func countVisibleStandardWindowsInsteadOfCaptureSurfaces() {
        let frame = CGRect(x: 12, y: 40, width: 480, height: 400)
        let helper = CGRect(x: 18, y: 41, width: 66, height: 20)
        let visible = [helper, frame]
        let main = SingleWindow.Window(subrole: "AXStandardWindow", minimized: false, frame: frame)
        let floating = SingleWindow.Window(subrole: "AXFloatingWindow", minimized: false, frame: helper)
        let dialog = SingleWindow.Window(subrole: "AXDialog", minimized: false, frame: helper)
        let small = SingleWindow.Window(subrole: "AXStandardWindow", minimized: false, frame: helper)
        #expect(SingleWindow.uniqueIndex([main], visible: visible) == 0)
        #expect(SingleWindow.uniqueIndex([floating, main], visible: visible) == 1)
        #expect(SingleWindow.uniqueIndex([small, main], visible: visible) == nil)
        #expect(SingleWindow.uniqueIndex([dialog, main], visible: visible) == nil)
        #expect(SingleWindow.uniqueIndex([main], visible: [helper]) == nil)
        #expect(SingleWindow.uniqueIndex([.init(subrole: main.subrole, minimized: true, frame: frame)], visible: visible) == nil)
    }

    @Test func refuseEditableOrDialogFocus() {
        #expect(SingleWindow.permitsRole("AXWebArea", subrole: "", editable: false))
        #expect(!SingleWindow.permitsRole("AXWebArea", subrole: "", editable: true))
        for role in ["", "AXTextField", "AXSearchField", "AXTextArea", "AXComboBox", "AXSheet", "AXMenu"] {
            #expect(!SingleWindow.permitsRole(role, subrole: "", editable: false))
        }
        for subrole in ["AXSecureTextField", "AXApplicationDialog", "AXApplicationAlertDialog"] {
            #expect(!SingleWindow.permitsRole("AXGroup", subrole: subrole, editable: false))
        }
    }

    @Test func oneKeyDownAndUpOnlyWhileTheBindingStillHolds() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .background, targetApp: "Fixture", poster: poster)
        ex.frontmostPID = { nil }
        ex.targetAlive = { $0 == target }
        for reason in ["window", "replaced", "stopped", "matched"] {
            ex.boundTarget = { target }
            let result = ex.execute(.press(keys: ["down"]), mapping: nil, singleWindow: { id in
                #expect(id == target)
                if reason == "replaced" { ex.boundTarget = { nil } }
                if reason == "stopped" { ex.cancel() }
                return reason == "window" ? .denied : .ready
            })
            #expect(result.ok == (reason == "matched"))
            if reason != "matched" { #expect(poster.log.isEmpty) }
        }
        #expect(poster.log.map { $0.0.kind } == [.keyDown, .keyUp])
        #expect(poster.log.allSatisfy { $0.1 == .process(target.pid) && $0.0.key == "down" })
        #expect(ex.held.isEmpty)
    }

    @Test func modifiersMustClearWithinTheOriginalAuthority() {
        var checks = 0
        let released = SingleWindow.waitForPlainKey(modifiersClear: { checks >= 1 },
                                                   allowed: { checks < 2 }, yield: { checks += 1 })
        #expect(released && checks == 1)
        let interrupted = SingleWindow.waitForPlainKey(modifiersClear: { checks >= 2 },
                                                       allowed: { checks < 2 }, yield: { checks += 1 })
        #expect(!interrupted && checks == 2)
    }

    @Test func invalidGesturesNeverPost() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .background, targetApp: "Fixture", poster: poster)
        ex.boundTarget = { target }
        ex.targetAlive = { _ in true }
        for command in [Command.press(keys: ["shift", "left"]), .press(keys: ["return"]), .type(text: "test"),
                        .hold(key: "down"), .click(x: 1, y: 1, button: .left, count: 1)] {
            #expect(!ex.execute(command, mapping: nil, singleWindow: { _ in .ready }).ok)
        }
        ex.mode = .drive
        #expect(!ex.execute(.press(keys: ["down"]), mapping: nil, singleWindow: { _ in .ready }).ok)
        #expect(poster.log.isEmpty)
    }

    @MainActor @Test(arguments: ["queued", "before", "permission", "focus", "scope", "layout", "expired", "process"])
    func anAdvancedFrameOnlyReturnsADistinctRefusalIfEveryOtherCheckPasses(_ change: String) async {
        var config = SessionConfig()
        config.mode = .background
        config.captureMode = .app
        config.targetApp = "Fixture"
        let session = ClientSession(config: config)
        let map = Mapping(shotW: 100, shotH: 100, display: LinkedDisplayTests.layout.members[7]!.geometry)
        session.latest = map
        session.frames[1] = map
        session.history.record(seq: 1, ts: session.clock.now() - (change == "expired" ? 10 : 0), changedRect: nil)
        session.windowProofs[1] = SingleWindow(target: target, stillFocused: { change != "focus" })
        session.windowPermission = { change != "permission" }
        session.inventory = { change == "layout" ? nil : LinkedDisplayTests.layout }
        session.executor.boundTarget = { target }
        session.executor.targetAlive = { $0 == target && change != "process" }
        var result: ExecOutcome?
        session.events.commandDone = { _, outcome in result = outcome }
        let block = DispatchSemaphore(value: 0)
        session.work.async { block.wait() }
        if change == "before" {
            session.history.record(seq: 2, ts: session.clock.now(), changedRect: [])
            session.windowProofs[2] = session.windowProofs[1]
        }
        session.handle(Envelope(type: EventType.commands, ts: 1, data: [
            "cmds": [["cmd_id": "stale", "mode": "background", "line": "press down", "frame_seq": 1, "single_window": true]]
        ]))
        #expect(session.inputUnfinished)
        if change != "before" { session.history.record(seq: 2, ts: session.clock.now(), changedRect: [0, 0, 50, 50]) }
        if change == "scope" { session.framesHeld = (.noAccess, session.clock.now()) }
        block.signal()
        await PointerDispatchTests().waitUntil { result != nil }
        #expect(result?.error == (["before", "queued"].contains(change) ? "strategy_frame_advanced" : "stale_target"))
        #expect(session.executor.postedCount == 0)
    }
}
