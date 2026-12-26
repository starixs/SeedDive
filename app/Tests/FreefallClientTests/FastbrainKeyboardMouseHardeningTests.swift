import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@MainActor @Suite("Fastbrain Keyboard/Mouse Hardening & Native Copy Feedback")
struct FastbrainKeyboardMouseHardeningTests {
    private let display = PointerDispatchTests.display

    private func makeLumaGrid(w: Int = 1280, h: Int = 800, fill: UInt8 = 40,
                              patch: CGRect? = nil, patchVal: UInt8 = 230) -> FrameLumaGrid {
        let cols = FrameGate.cols
        let rows = FrameGate.rows
        var samples = [UInt8](repeating: fill, count: 3 * cols * rows)
        if let r = patch {
            for row in 0..<rows {
                let y = Double(row) * Double(h) / Double(rows)
                for col in 0..<cols {
                    let x = Double(col) * Double(w) / Double(cols)
                    if r.contains(CGPoint(x: x, y: y)) {
                        let idx = row * cols + col
                        samples[idx] = patchVal
                        samples[cols * rows + idx] = patchVal
                        samples[2 * cols * rows + idx] = patchVal
                    }
                }
            }
        }
        return FrameLumaGrid(cols: cols, rows: rows, width: w, height: h, samples: samples)
    }

    private func makeSession(mode: InputMode, poster: EventPoster, confirmations: Bool = true) -> ClientSession {
        var config = SessionConfig()
        config.mode = mode
        config.captureEnabled = false
        config.inputTap = false
        config.seedDirect = true
        config.confirmations = confirmations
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
        s.history.record(seq: 1, ts: 100.0, changedRect: [], grid: makeLumaGrid(fill: 40), captured: 100.0, display: display)
        return s
    }

    private func send(_ item: [String: JSONValue], to s: ClientSession) async throws -> ExecOutcome {
        var result: ExecOutcome?
        s.events.commandDone = { _, out in result = out }
        s.handle(Envelope(type: EventType.commands, ts: 100.1, data: ["cmds": [.object(item)]]))
        let deadline = ContinuousClock.now + .seconds(2)
        while result == nil && ContinuousClock.now < deadline { await Task.yield() }
        return try #require(result)
    }

    @Test("confirm_token survives turn-end Listening label and still revokes on Paused")
    func confirmTokenSurvivesListeningAndRevokesOnPaused() async throws {
        let poster = RecordingPoster()
        let s = makeSession(mode: .drive, poster: poster, confirmations: true)
        s.readFocusedOutcome = { .resolved(AXTargetSnapshot(role: "AXTextArea", title: "发送消息给张三")) }

        s.handle(Envelope(type: EventType.labelUpdated, ts: 100.01, data: ["label": "Working"]))
        let first = try await send([
            "cmd_id": "c1", "line": "press enter", "mode": "drive",
            "frame_seq": 1, "frame_ts": 100.0, "epoch": 0, "confirm_handoff": true,
        ], to: s)
        #expect(!first.ok && first.error == "local_ax_guard_confirm")
        let token = try #require(first.observed["confirm_token"])

        // Turn ends -> Python emits Listening -> token MUST remain valid
        s.handle(Envelope(type: EventType.labelUpdated, ts: 100.05, data: ["label": "Listening"]))
        #expect(!s.acceptsTakeover)

        s.handle(Envelope(type: EventType.labelUpdated, ts: 101.01, data: ["label": "Working"]))
        let approved = try await send([
            "cmd_id": "c2", "line": "press enter", "mode": "drive",
            "frame_seq": 1, "frame_ts": 100.0, "epoch": 0, "confirm_token": .string(token),
        ], to: s)
        #expect(approved.ok)
        #expect(!poster.log.isEmpty)

        // Explicit Paused still revokes an unanswered confirm_token
        let second = try await send([
            "cmd_id": "c3", "line": "press enter", "mode": "drive",
            "frame_seq": 1, "frame_ts": 100.0, "epoch": 1, "confirm_handoff": true,
        ], to: s)
        let token2 = try #require(second.observed["confirm_token"])
        s.handle(Envelope(type: EventType.labelUpdated, ts: 102.0, data: ["label": "Paused"]))
        let afterPaused = try await send([
            "cmd_id": "c4", "line": "press enter", "mode": "drive",
            "frame_seq": 1, "frame_ts": 100.0, "epoch": 1, "confirm_token": .string(token2),
        ], to: s)
        #expect(!afterPaused.ok && afterPaused.error == "stale_target")
    }

    @Test("double_click completes click 2 after click 1 highlights target while still vetoing hover hijacks before click 1")
    func doubleClickDoesNotSelfVetoClick2() async throws {
        final class MutatingPoster: EventPoster {
            var log: [(OSEvent, PostTarget)] = []
            let trigger: (OSEvent) -> Void
            init(trigger: @escaping (OSEvent) -> Void) { self.trigger = trigger }
            func post(_ e: OSEvent, to target: PostTarget) throws {
                log.append((e, target))
                trigger(e)
            }
        }

        // 1. Click 1 highlights row before Click 2 -> MUST succeed in both drive & background
        for mode in [InputMode.drive, InputMode.background] {
            var sessionRef: ClientSession?
            let poster = MutatingPoster { e in
                guard e.kind == .mouseUp && e.clickState == 1, let s = sessionRef else { return }
                let highlighted = self.makeLumaGrid(fill: 40, patch: CGRect(x: 610, y: 380, width: 60, height: 40), patchVal: 220)
                let m = Mapping(shotW: 1280, shotH: 800, display: self.display)
                s.frames[2] = m
                s.latest = m
                s.history.record(seq: 2, ts: 100.04, changedRect: [610, 380, 60, 40], grid: highlighted, captured: 100.04, display: self.display)
            }
            let s = makeSession(mode: mode, poster: poster, confirmations: true)
            sessionRef = s
            let out = try await send([
                "cmd_id": .string("dbl_\(mode.rawValue)"), "line": "double 640 400", "mode": .string(mode.rawValue),
                "frame_seq": 1, "frame_ts": 100.0, "epoch": 0,
            ], to: s)
            #expect(out.ok, "double_click in \(mode.rawValue) should not self-veto click 2")
            #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 2)
        }

        // 2. Hover popup mutates target right after mouseMove BEFORE click 1 mouseDown -> MUST still veto
        var hoverSessionRef: ClientSession?
        let hoverPoster = MutatingPoster { e in
            guard e.kind == .mouseMove, let s = hoverSessionRef else { return }
            let popup = self.makeLumaGrid(fill: 40, patch: CGRect(x: 610, y: 380, width: 60, height: 40), patchVal: 230)
            let m = Mapping(shotW: 1280, shotH: 800, display: self.display)
            s.frames[2] = m
            s.latest = m
            s.history.record(seq: 2, ts: 100.02, changedRect: [610, 380, 60, 40], grid: popup, captured: 100.02, display: self.display)
        }
        let hs = makeSession(mode: .drive, poster: hoverPoster, confirmations: true)
        hoverSessionRef = hs
        let hoverOut = try await send([
            "cmd_id": "dbl_hover", "line": "double 640 400", "mode": "drive",
            "frame_seq": 1, "frame_ts": 100.0, "epoch": 0,
        ], to: hs)
        #expect(!hoverOut.ok && hoverOut.error == "stale_target")
        #expect(hoverPoster.log.filter { $0.0.kind == .mouseDown }.isEmpty)
    }

    @Test("Keys.swift matches Python right-modifier aliases and cmd++")
    func keysRightModifierParity() {
        #expect(Keys.parseCombo("rightctrl+c") == ["rightcontrol", "c"])
        #expect(Keys.parseCombo("rightalt+c") == ["rightoption", "c"])
        #expect(Keys.parseCombo("rightwin+c") == ["rightcmd", "c"])
        #expect(Keys.parseCombo("cmd++") == ["cmd", "+"])
    }

    @Test("Background click keeps pixelHit and text_target binding even when confirmations are off")
    func backgroundClickBindsTextTargetWithConfirmationsOff() async throws {
        let poster = RecordingPoster()
        let s = makeSession(mode: .background, poster: poster, confirmations: false)
        s.executor.preferAX = true
        let proc = ProcessIdentity(pid: 42424, startSec: 1000, startUsec: 0)
        s.executor.screenClickProcess = { _ in proc }
        s.executor.targetAlive = { $0 == proc }
        var pixelHitCalls = 0
        s.executor.pixelHit = { _, pt in
            pixelHitCalls += 1
            return Executor.PixelHit(
                pid: proc.pid,
                frame: CGRect(x: pt.x - 40, y: pt.y - 20, width: 80, height: 40),
                enabled: true,
                insert: { _, _ in ExecOutcome(ok: true, via: "ax-insert", postedAt: s.clock.now(), observed: ["ax_result": "insertion_verified"]) },
                press: nil
            )
        }

        let out = try await send([
            "cmd_id": "bg_off_1", "line": "click 640 400", "mode": "background",
            "frame_seq": 1, "frame_ts": 100.0, "epoch": 0,
        ], to: s)
        #expect(out.ok)
        #expect(pixelHitCalls == 1)
        #expect(out.observed["text_target"] == "bound")
    }

    @Test("copyRegion emits native overlayMark status feedback and stays blocked in readonly_mode")
    func copyRegionFeedbackAndReadonlyLock() async throws {
        let poster = RecordingPoster()
        let s = makeSession(mode: .drive, poster: poster, confirmations: true)
        var marks: [OverlayMark] = []
        var written = 0
        s.events.overlayMark = { marks.append($0) }
        s.executor.writeClipboard = { d in written = d.count; return true }
        // Valid 1x1 PNG header bytes (writeClipboard is stubbed, copyPicture checks PNG signature)
        let tinyPNG = Data([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00]).base64EncodedString()

        // 1. readonly_mode=true vetoes before clipboard write
        let blocked = try await send([
            "cmd_id": "cp_ro", "line": "copy 100 200 300 150", "mode": "drive",
            "frame_seq": 1, "frame_ts": 100.0, "epoch": 0, "readonly_mode": true,
            "image": ["png": .string(tinyPNG), "width": 1, "height": 1],
        ], to: s)
        #expect(!blocked.ok && blocked.error == "readonly_mode")
        #expect(written == 0 && marks.isEmpty)

        // 2. Normal copy writes clipboard and emits native `copy` OverlayMark
        let ok = try await send([
            "cmd_id": "cp_ok", "line": "copy 100 200 300 150", "mode": "drive",
            "frame_seq": 1, "frame_ts": 100.0, "epoch": 0,
            "image": ["png": .string(tinyPNG), "width": 1, "height": 1],
        ], to: s)
        #expect(ok.ok && ok.via == "clipboard" && ok.observed["copied"] == "picture")
        #expect(written > 0)
        #expect(marks.count == 1 && marks[0].kind == "copy" && marks[0].rect != nil)
    }
}
