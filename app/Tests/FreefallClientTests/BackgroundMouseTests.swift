import AppKit
import ApplicationServices
import Testing
@testable import FreefallClient
import FreefallCore

@Suite struct BackgroundMouseTests {
    let windows: [CGEventPoster.Window] = [
        (42, CGRect(x: -700, y: 100, width: 600, height: 400)),
        (43, CGRect(x: -100, y: 100, width: 600, height: 400))
    ]

    @MainActor @Test(arguments: [LiveProviders.raixisSkydive, LiveProviders.qwenDirect],
                                [InputMode.drive, .background])
    func sessionLiveOpen(_ provider: String, _ mode: InputMode) async throws {
        let app = FileManager.default.temporaryDirectory.appendingPathComponent("\(UUID()).app")
        let contents = app.appendingPathComponent("Contents")
        try FileManager.default.createDirectory(at: contents, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: app) }
        let info = try PropertyListEncoder().encode(["CFBundleIdentifier": "org.test.Finch"])
        try info.write(to: contents.appendingPathComponent("Info.plist"))

        var config = SessionConfig()
        config.mode = mode
        config.driveConsent = true
        config.captureEnabled = false
        let poster = RecordingPoster()
        let session = ClientSession(config: config, overlay: nil, poster: poster)
        let ex = session.executor
        ex.resolveOpen = { _ in .app(path: app.path) }
        ex.performOpen = { _, activate in
            #expect(activate == (mode == .drive))
            return nil
        }
        let target = ProcessIdentity(pid: 2147483647, startSec: 1, startUsec: 0)
        var owner = ProcessIdentity(pid: 2147483646, startSec: 1, startUsec: 0)
        var running: pid_t? = target.pid
        ex.runningPID = { path in mode == .background && path == app.path ? running : nil }
        var instance = target
        ex.processIdentity = { $0 == instance.pid ? instance : nil }
        ex.frontmostPID = { nil }
        ex.screenClickProcess = { _ in owner }
        ex.targetAlive = { $0 == owner }
        ex.preferAX = false
        session.readAppClickTarget = { _, _ in nil }
        // This process exists only in the fixture. Its Return key has no
        // focused AX control. Never query a host app or depend on TCC.
        session.readAppFocusedTarget = { _ in nil }
        session.startLive(provider: provider)
        session.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": .string(provider)]))

        func send(_ seq: UInt32, _ line: String) async throws -> ExecOutcome {
            var result: ExecOutcome?
            session.events.commandDone = { _, out in result = out }
            let map = Mapping(shotW: 100, shotH: 100, display: PointerDispatchTests.display)
            session.latest = map
            session.frames[seq] = map
            session.history.record(seq: seq, ts: session.clock.now(), changedRect: nil)
            session.handle(Envelope(type: EventType.commands, ts: 1, data: [
                "cmds": [["cmd_id": .string(String(seq)), "line": .string(line), "mode": .string(mode.rawValue), "frame_seq": .number(Double(seq))]]
            ]))
            let deadline = ContinuousClock.now + .seconds(5)
            while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }
            return try #require(result)
        }

        let opened = try await send(1, "open \"Quartz Finch\"")
        try #require(opened.ok && opened.observed["open"] == "app")
        if mode == .drive {
            #expect(opened.observed["opened_bundle"] == "org.test.Finch")
            #expect(opened.observed["opened_app"] == nil)
            return
        }
        let blocked = try await send(2, "click 10 10")
        #expect(blocked.error == "opened_app_not_at_target")
        let covered = try await send(3, "double 10 10")
        #expect(covered.error == "opened_app_not_at_target")
        let gestures = ["drag 10 10 20 20", "move 10 10", "scroll 10 10 0 1"]
        for (index, line) in gestures.enumerated() {
            let out = try await send(UInt32(4 + index), line)
            #expect(out.error == "opened_app_not_at_target")
        }
        #expect(poster.log.isEmpty)
        owner = target
        let clicked = try await send(7, "click 10 10")
        #expect(clicked.ok)
        let doubled = try await send(8, "double 10 10")
        #expect(doubled.ok)
        #expect(poster.log.allSatisfy { $0.1 == .process(target.pid) })
        #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 3)
        for (index, line) in (gestures + ["type \"test\"", "press enter"]).enumerated() {
            poster.clear()
            let out = try await send(UInt32(9 + index), line)
            #expect(out.ok, "Expected dispatch for \(line)")
            #expect(!poster.log.isEmpty && poster.log.allSatisfy { $0.1 == .process(target.pid) })
        }
        poster.clear()
        running = 2147483646
        let typed = try await send(14, "type \"test\"")
        #expect(typed.error == "opened_app_not_at_target")
        let pressed = try await send(15, "press enter")
        #expect(pressed.error == "opened_app_not_at_target")
        running = target.pid
        instance.startSec += 1
        let reused = try await send(16, "type \"test\"")
        #expect(reused.error == "opened_app_not_at_target")
        #expect(poster.log.isEmpty)
    }

    @Test func liveBackgroundOpenDoesNotSendInputToAReplacementProcess() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .background, poster: poster)
        let path = "/Applications/Example.app"
        ex.resolveOpen = { _ in .app(path: path) }
        ex.performOpen = { _, _ in nil }
        ex.runningPID = { _ in 2147483647 }
        #expect(ex.execute(.open(target: "Example"), mapping: nil, commandID: "a").ok)
        ex.runningPID = { _ in 2147483646 }
        let result = ex.execute(.type(text: "test"), mapping: nil, commandID: "b")
        #expect(result.error == "opened_app_not_at_target" && poster.log.isEmpty)
    }

    @Test func liveTextContinuationIsOneShotAndNeverFallsBackToKeyboard() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .background, targetApp: "Canvas", poster: poster)
        let target = ProcessIdentity(pid: 2147483647, startSec: 1, startUsec: 0)
        ex.boundTarget = { target }
        var alive = true
        ex.targetAlive = { $0 == target && alive }
        var focused = true
        var writes = 0
        ex.pixelHit = { pid, point in
            Executor.PixelHit(pid: pid, frame: CGRect(x: 20, y: 40, width: 30, height: 20),
                              enabled: true, insert: { _, text in
                guard focused, text == "test" else { return nil }
                writes += 1
                return ExecOutcome(ok: true, via: "ax-insert")
            }, press: nil)
        }
        let map = Mapping(shotW: 1512, shotH: 982, display: PointerDispatchTests.display)
        let click = Command.click(x: 30, y: 45, button: .left, count: 1)
        for change in ["success", "focus", "release", "pid", "id"] {
            alive = true
            let ack = ex.execute(click, mapping: map, directPixels: true, commandID: "c_1")
            #expect(ack.ok && ack.observed["text_target"] == "bound")
            let count = poster.log.count
            focused = change != "focus"
            alive = change != "pid"
            if change == "release" { ex.releaseAll() }
            let out = ex.execute(.type(text: "test"), mapping: nil, afterClick: change == "id" ? "c_0" : "c_1")
            #expect(out.ok == (change == "success"))
            #expect(!ex.execute(.type(text: "test"), mapping: nil, afterClick: "c_1").ok)
            #expect(poster.log.count == count && writes == 1)
        }
    }

    @Test func boundAXWriteProvesTheActualEditWithoutReturningDraftContents() throws {
        let ex = Executor(mode: .background, poster: RecordingPoster())
        ex.axTypeSettleTimeout = 0
        let long = String(repeating: "草稿", count: 120)
        for (before, range, after, text, verified) in [
            (long, nil, long + "新增", "新增", true),
            ("A😀B", NSRange(location: 1, length: 2), "A中B", "中", true),
            ("中间", NSRange(location: 1, length: 0), "中7间", "7", true),
            ("\n", nil, "a\u{00a0}b\r\n", "a b", true),
            ("7", nil, "77", "7", true),
            ("7", nil, "7", "7", false),
            ("7", nil, "7!", "7", false),
            ("a7b", NSRange(location: 3, length: 0), "a7b!", "7", false),
            ("draft", NSRange(location: 0, length: 1), "draft7", "7", false),
            ("draft", nil, "7", "7", false),
        ] as [(String, NSRange?, String, String, Bool)] {
            var writes = 0
            var field = Executor.AXTextField(
                readValue: { writes == 0 ? before : after }, isSettable: { $0 == kAXSelectedTextAttribute },
                set: { _, value in writes += 1; return value == text },
                summary: { Issue.record("A bound receipt needs no field summary"); return [:] }
            )
            field.readRange = { range }
            let out = try #require(ex.axType(text, field: field, planned: [], bound: true))
            #expect(writes == 1)
            #expect(out.ok == verified)
            if verified {
                #expect(out.observedJSON == .object(["via": .string("ax-insert"), "ax_result": .string("insertion_verified")]))
            } else {
                #expect(out.error == "insertion_unverified" && out.observed.isEmpty)
            }
        }
    }

    @Test func boundAXInvalidSelectionOrUnreadableDraftDoesNotWrite() {
        let ex = Executor(mode: .background, poster: RecordingPoster())
        for range in [NSRange(location: 1, length: 0), NSRange(location: 0, length: 1), NSRange(location: 0, length: Int.max),
                      NSRange(location: NSNotFound, length: 0), nil] {
            var field = Executor.AXTextField(
                readValue: { range == nil ? nil : "😀" }, isSettable: { _ in true },
                set: { _, _ in Issue.record("Unexpected write"); return false }
            )
            field.readRange = { range }
            #expect(ex.axType("x", field: field, planned: [], bound: true) == nil)
        }
    }

    @Test func boundAXAppendRequiresAnExactReadbackAndNeverReadsSecureText() {
        let ex = Executor(mode: .background, poster: RecordingPoster())
        ex.axTypeSettleTimeout = 0
        for secure in [false, true] {
            var draft = "hello "
            var field = Executor.AXTextField(
                isSecure: secure, readValue: { #expect(!secure); return draft },
                isSettable: { $0 == kAXValueAttribute }, set: { _, value in draft = value; return true }
            )
            field.readRange = { #expect(!secure); return NSRange(location: draft.utf16.count, length: 0) }
            let out = ex.axType("abc", field: field, planned: [], bound: true)
            if secure {
                #expect(out == nil && draft == "hello ")
            } else {
                #expect(draft == "hello abc")
                #expect(out?.observedJSON == .object(["via": .string("ax-value"), "ax_result": .string("insertion_verified")]))
            }
        }
    }

    @Test func liveSingleClickUsesOnlyTheExactButtonAndNeverReplaysAnUncertainPress() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .background, targetApp: "Canvas", poster: poster)
        let target = ProcessIdentity(pid: 2147483647, startSec: 1, startUsec: 0)
        ex.boundTarget = { target }
        var alive = true
        ex.targetAlive = { $0 == target && alive }
        let map = Mapping(shotW: 1512, shotH: 982, display: PointerDispatchTests.display)
        let click = Command.click(x: 30, y: 45, button: .left, count: 1)
        var presses = 0
        var enabled = true
        var result = AXError.success
        var pid = target.pid
        var frame = CGRect(x: 20, y: 40, width: 30, height: 20)
        ex.pixelHit = { requested, point in
            #expect(requested == target.pid)
            #expect(frame.contains(point) || frame == .zero)
            return Executor.PixelHit(pid: pid, frame: frame, enabled: enabled) {
                presses += 1
                return result
            }
        }
        let out = ex.execute(click, mapping: map, directPixels: true)
        #expect(out.ok && out.via == "ax-press" && presses == 1 && poster.log.isEmpty)
        result = .cannotComplete
        let uncertain = ex.execute(click, mapping: map, directPixels: true)
        #expect(!uncertain.ok && presses == 2 && poster.log.isEmpty)
        pid -= 1
        #expect(ex.execute(click, mapping: map, directPixels: true).error == "stale_target")
        pid = target.pid
        frame = .zero
        #expect(ex.execute(click, mapping: map, directPixels: true).error == "stale_target")
        #expect(presses == 2 && poster.log.isEmpty)
        frame = CGRect(x: 20, y: 40, width: 30, height: 20)
        enabled = false
        #expect(ex.execute(click, mapping: map, directPixels: true).error == "element_disabled")
        #expect(presses == 2 && poster.log.isEmpty)
        enabled = true
        result = .actionUnsupported
        #expect(ex.execute(click, mapping: map, directPixels: true).via == "pid-events")
        #expect(presses == 3 && poster.log.filter { $0.0.kind == .mouseDown }.count == 1)
        #expect(poster.log.allSatisfy { $0.1 == .process(target.pid) })
        poster.clear()
        ex.pixelHit = { _, _ in alive = false; return nil }
        #expect(ex.execute(click, mapping: map, directPixels: true).error == "stale_target")
        #expect(poster.log.isEmpty)
    }

    @Test func pixelHitClimbsPassiveLeafToEnclosingButtonOnly() {
        let pid: pid_t = 4242
        let pt = CGPoint(x: 30, y: 45)
        let btnRect = CGRect(x: 20, y: 40, width: 60, height: 24)
        var presses = 0
        func cand(_ role: String, pid p: pid_t = pid, rect: CGRect? = btnRect, enabled: Bool = true, canPress: Bool = false) -> Executor.AXClickCandidate {
            Executor.AXClickCandidate(
                pid: p, role: role, frame: { rect }, enabled: { enabled },
                canPress: { canPress }, summary: { [:] },
                press: { presses += 1; return .success }
            )
        }
        // Clicking text or icon inside a pressable button resolves to the button.
        for leaf in ["AXStaticText", "AXImage"] {
            let hit = Executor.resolvePixelHitChain(pid: pid, point: pt, chain: [
                cand(leaf),
                cand("AXButton", canPress: true),
            ])
            #expect(hit != nil && hit?.enabled == true)
            #expect(hit?.press?() == .success)
        }
        #expect(presses == 2)
        // Plain text inside a container never climbs past the container to an ancestor button.
        let containerBlocked = Executor.resolvePixelHitChain(pid: pid, point: pt, chain: [
            cand("AXStaticText"),
            cand("AXGroup"),
            cand("AXButton", canPress: true),
        ])
        #expect(containerBlocked == nil)
        // Parent button whose bounds do not contain the click point is ignored.
        let outsideParent = Executor.resolvePixelHitChain(pid: pid, point: pt, chain: [
            cand("AXStaticText"),
            cand("AXButton", rect: CGRect(x: 200, y: 200, width: 40, height: 20), canPress: true),
        ])
        #expect(outsideParent == nil)
        // Disabled parent button is surfaced (not silently downgraded to coordinate click).
        let disabledParent = Executor.resolvePixelHitChain(pid: pid, point: pt, chain: [
            cand("AXStaticText"),
            cand("AXButton", enabled: false, canPress: true),
        ])
        #expect(disabledParent != nil && disabledParent?.enabled == false)
    }

    @Test func gesturesKeepTheirWindowEventsEvenOverAButton() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .background, targetApp: "Canvas", poster: poster)
        let target = ProcessIdentity(pid: 2147483647, startSec: 1, startUsec: 0)
        ex.boundTarget = { target }
        ex.targetAlive = { $0 == target }
        ex.pixelHit = { _, _ in Issue.record("Gesture was collapsed to a press"); return nil }
        let map = Mapping(shotW: 1512, shotH: 982, display: PointerDispatchTests.display)
        for cmd in [Command.drag(x1: 30, y1: 45, x2: 80, y2: 90),
                    .click(x: 30, y: 45, button: .left, count: 2),
                    .click(x: 30, y: 45, button: .right, count: 1)] {
            let out = ex.execute(cmd, mapping: map, directPixels: true)
            #expect(out.ok && out.via == "pid-events")
            #expect(poster.log.map { $0.0 } == out.planned)
            #expect(poster.log.allSatisfy { $0.1 == .process(target.pid) })
            poster.clear()
        }
    }

    @Test(arguments: [InputMode.drive, .background])
    func dragReceiptExcludesMotionBeforeRelease(_ mode: InputMode) throws {
        final class TimingPoster: EventPoster {
            let clock = SessionClock()
            var motion: Double?
            var release: Double?
            var releases = 0
            func post(_ e: OSEvent, to target: PostTarget) {
                if e.kind == .mouseDrag { motion = clock.now() }
                if e.kind == .mouseUp {
                    release = clock.now()
                    releases += 1
                }
            }
        }
        let poster = TimingPoster()
        let ex = Executor(mode: mode, targetApp: mode == .background ? "Canvas" : nil, poster: poster, clock: poster.clock)
        ex.boundTarget = { ProcessIdentity(pid: 42, startSec: 1, startUsec: 0) }
        ex.targetAlive = { _ in true }
        let map = Mapping(shotW: 1512, shotH: 982, display: PointerDispatchTests.display)
        let out = ex.execute(.drag(x1: 30, y1: 45, x2: 80, y2: 90), mapping: map, directPixels: true)
        #expect(out.ok && ex.held.isEmpty && poster.releases == 1)
        let posted = try #require(out.postedAt)
        let motion = try #require(poster.motion)
        let release = try #require(poster.release)
        #expect(posted >= motion && posted <= release)
    }

    @Test func cancellingADragReleasesOnceAtTheStartAndDropsTheRest() {
        final class InterruptingPoster: EventPoster {
            weak var executor: Executor?
            var posted: [OSEvent] = []
            func post(_ e: OSEvent, to target: PostTarget) throws {
                #expect(target == .process(42))
                posted.append(e)
                if e.kind == .mouseDrag { executor?.cancel() }
            }
        }
        let poster = InterruptingPoster()
        let ex = Executor(mode: .background, targetApp: "Canvas", poster: poster)
        poster.executor = ex
        ex.boundTarget = { ProcessIdentity(pid: 42, startSec: 1, startUsec: 0) }
        ex.targetAlive = { _ in true }
        let map = Mapping(shotW: 1512, shotH: 982, display: PointerDispatchTests.display)
        let out = ex.execute(.drag(x1: 30, y1: 45, x2: 80, y2: 90), mapping: map, directPixels: true)
        #expect(!out.ok && ex.held.isEmpty)
        let mouse = poster.posted.filter { $0.kind != .sleep }
        // The only remaining drag event returns to the press point before release.
        #expect(mouse.map(\.kind) == [.mouseMove, .mouseDown, .mouseDrag, .mouseDrag, .mouseUp])
        #expect(mouse.suffix(2).allSatisfy { $0.x == mouse.first?.x && $0.y == mouse.first?.y })
        #expect(ex.releaseAll().isEmpty)
    }

    // Serialize AppKit event conversion on the main actor.
    @MainActor @Test func retinaCropMarkerHitsWindowLocalPoint() throws {
        // Source click from test_retina_crop_marker_maps_from_full_canvas_to_capture.
        let crop = DisplayGeometry(id: 7, x: -750, y: 50, widthPt: 800, heightPt: 500, scale: 2)
        let frame = CapturedFrame(jpeg: Data(), seq: 17, ts: 1, width: 1280, height: 800,
                                  display: crop, cropped: true, windows: 1)
        var held = HeldState()
        let events = try EventPlanner.plan(.click(x: 320, y: 434, button: .left, count: 1),
                                           mapping: frame.mapping, held: &held, backgroundPixels: true)
        let poster = CGEventPoster()
        let clicks = events.filter { $0.kind == .mouseDown || $0.kind == .mouseUp }
        #expect(clicks.map(\.kind) == [.mouseDown, .mouseUp])
        for click in clicks {
            let point = try CGPoint(x: #require(click.x), y: #require(click.y))
            let event = try poster.processMouse(click, pid: 888, point: point, windows: windows)
            let ns = try #require(NSEvent(cgEvent: event))
            #expect(ns.windowNumber == 42)
            #expect(abs(event.location.x - 150.3) < 0.01)
            #expect(abs(event.location.y - 221.6) < 0.01)
        }
    }

    @MainActor @Test func dragStaysInPressedWindowAcrossBoundary() throws {
        let poster = CGEventPoster()
        var numbers = Set<Int>()
        for (kind, x, localX) in [(OSEvent.Kind.mouseDown, -650, 50), (.mouseDrag, -80, 620), (.mouseUp, -60, 640)] {
            let event = try poster.processMouse(OSEvent(kind, flags: CGEventFlags.maskShift.rawValue),
                                               pid: 888, point: CGPoint(x: x, y: 180), windows: windows)
            let ns = try #require(NSEvent(cgEvent: event))
            #expect(ns.windowNumber == 42)
            #expect(event.location == CGPoint(x: localX, y: 80))
            #expect(event.getIntegerValueField(.eventSourceUserData) == StarDive.eventTag)
            #expect(ns.modifierFlags.contains(.shift))
            if kind == .mouseDrag { #expect(event.flags.contains(.maskNonCoalesced)) }
            numbers.insert(ns.eventNumber)
        }
        #expect(numbers.count == 1)
        let next = try poster.processMouse(OSEvent(.mouseDown, button: .right, clickState: 2),
                                           pid: 888, point: CGPoint(x: 10, y: 180), windows: windows)
        let click = try #require(NSEvent(cgEvent: next))
        #expect(click.windowNumber == 43)
        #expect(click.type == .rightMouseDown)
        #expect(click.clickCount == 2)
    }

    @Test func noFallbackToUnrelatedWindow() throws {
        let poster = CGEventPoster()
        #expect(throws: PostError.self) {
            try poster.processMouse(OSEvent(.mouseDown), pid: 888, point: .zero, windows: windows)
        }
        _ = try poster.processMouse(OSEvent(.mouseDown), pid: 888, point: CGPoint(x: -650, y: 180), windows: windows)
        #expect(throws: PostError.self) {
            try poster.processMouse(OSEvent(.mouseDrag), pid: 888, point: CGPoint(x: 10, y: 180), windows: [windows[1]])
        }
    }

    @MainActor @Test func matchingWindowsIncludesVisiblePopupsInZOrderAndSkipsTransparentOrExtremeLayers() throws {
        func entry(id: CGWindowID, pid: pid_t = 888, layer: Int, alpha: Double = 1.0,
                   onscreen: Bool = true, frame: CGRect) -> [String: Any] {
            [
                kCGWindowIsOnscreen as String: onscreen,
                kCGWindowOwnerPID as String: pid,
                kCGWindowLayer as String: layer,
                kCGWindowAlpha as String: alpha,
                kCGWindowNumber as String: id,
                kCGWindowBounds as String: frame.dictionaryRepresentation as NSDictionary,
            ]
        }
        let popupLayer = Int(CGWindowLevelForKey(.popUpMenuWindow))
        let screenSaverLayer = Int(CGWindowLevelForKey(.screenSaverWindow))
        let info: [[String: Any]] = [
            entry(id: 1, layer: screenSaverLayer, frame: CGRect(x: 0, y: 0, width: 800, height: 600)),
            entry(id: 2, layer: 3, alpha: 0.0, frame: CGRect(x: 0, y: 0, width: 800, height: 600)),
            entry(id: 3, layer: popupLayer, frame: CGRect(x: 200, y: 200, width: 220, height: 180)),
            entry(id: 4, layer: 0, frame: CGRect(x: 0, y: 0, width: 0, height: 0)),
            entry(id: 5, pid: 999, layer: 0, frame: CGRect(x: 0, y: 0, width: 800, height: 600)),
            entry(id: 6, layer: 0, onscreen: false, frame: CGRect(x: 0, y: 0, width: 800, height: 600)),
            entry(id: 7, layer: 0, frame: CGRect(x: 100, y: 100, width: 600, height: 400)),
            entry(id: 8, layer: -1, frame: CGRect(x: 0, y: 0, width: 800, height: 600)),
        ]
        let matched = CGEventPoster.matchingWindows(from: info, pid: 888)
        #expect(matched.map(\.id) == [3, 7])

        let poster = CGEventPoster()
        let onPopup = try poster.processMouse(OSEvent(.mouseDown), pid: 888, point: CGPoint(x: 240, y: 250), windows: matched)
        #expect(try #require(NSEvent(cgEvent: onPopup)).windowNumber == 3)
        #expect(onPopup.location == CGPoint(x: 40, y: 50))
        _ = try poster.processMouse(OSEvent(.mouseUp), pid: 888, point: CGPoint(x: 240, y: 250), windows: matched)

        let onMain = try poster.processMouse(OSEvent(.mouseDown), pid: 888, point: CGPoint(x: 120, y: 140), windows: matched)
        #expect(try #require(NSEvent(cgEvent: onMain)).windowNumber == 7)
        #expect(onMain.location == CGPoint(x: 20, y: 40))
    }

    @Test func axClickPreservesCoordinateClicksOnTextAndContainersWhilePressingExactButtons() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .background, poster: poster)
        let targetPID: pid_t = 9001
        ex.lastPID = targetPID
        let p = CGPoint(x: 120, y: 80)

        func candidate(pid: pid_t = targetPID, role: String, frame: CGRect? = CGRect(x: 100, y: 60, width: 80, height: 40),
                       enabled: Bool = true, canPress: Bool = false, result: AXError = .success,
                       onPress: (() -> Void)? = nil) -> Executor.AXClickCandidate {
            Executor.AXClickCandidate(
                pid: pid, role: role, frame: { frame }, enabled: { enabled }, canPress: { canPress },
                summary: { ["role": role] }, press: { onPress?(); return result }
            )
        }

        // Text field hits must fall through to coordinate clicks (never replaced by AXFocus).
        #expect(ex.resolveAXClick([candidate(role: "AXTextField", canPress: true)], planned: [], cursor: p) == nil)
        #expect(ex.resolveAXClick([candidate(role: "AXSearchField")], planned: [], cursor: p) == nil)

        // Passive label inside a button whose bounds contain the click presses the button once.
        var presses = 0
        let viaLeaf = ex.resolveAXClick([
            candidate(role: "AXStaticText"),
            candidate(role: "AXButton", canPress: true, onPress: { presses += 1 }),
        ], planned: [], cursor: p)
        #expect(viaLeaf?.ok == true && viaLeaf?.via == "ax-press" && presses == 1)

        // Passive label inside a button whose bounds do NOT contain the click falls through.
        let offBounds = ex.resolveAXClick([
            candidate(role: "AXImage"),
            candidate(role: "AXButton", frame: CGRect(x: 400, y: 400, width: 40, height: 20), canPress: true,
                      onPress: { presses += 1 }),
        ], planned: [], cursor: p)
        #expect(offBounds == nil && presses == 1)

        // Container hits never walk up to an unrelated enclosing button.
        let viaContainer = ex.resolveAXClick([
            candidate(role: "AXGroup"),
            candidate(role: "AXButton", canPress: true, onPress: { presses += 1 }),
        ], planned: [], cursor: p)
        #expect(viaContainer == nil && presses == 1)

        // Unsupported press falls back; uncertain press stops without replay; disabled stops.
        #expect(ex.resolveAXClick([candidate(role: "AXButton", canPress: true, result: .actionUnsupported)],
                                  planned: [], cursor: p) == nil)
        let uncertain = ex.resolveAXClick([candidate(role: "AXButton", canPress: true, result: .cannotComplete)],
                                          planned: [], cursor: p)
        #expect(uncertain?.ok == false && uncertain?.error == "press_unverified")
        let disabled = ex.resolveAXClick([candidate(role: "AXButton", enabled: false, canPress: true)],
                                         planned: [], cursor: p)
        #expect(disabled?.ok == false && disabled?.error == "element_disabled")
    }
}
