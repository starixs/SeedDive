import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Instant commands and pointer tolerance on the client. Offline: nothing is
/// opened, posted or captured (`performOpen` is replaced).
@Suite struct InstantClientTests {
    final class Opens { var calls: [(OpenTarget, Bool)] = [] }

    func executor(_ mode: InputMode, target: String? = nil, opens: Opens) -> Executor {
        let e = Executor(mode: mode, targetApp: target)
        e.resolveOpen = { name in
            switch name.lowercased() {
            case "safari": return .app(path: "/Applications/Safari.app")
            case "fixtureapp": return .app(path: "/tmp/FixtureApp.app")
            case "downloads": return .folder(path: "/Homes/me/Downloads")
            default: return nil
            }
        }
        e.performOpen = { t, activate in
            opens.calls.append((t, activate))
            return nil
        }
        return e
    }

    @Test(arguments: [false, true])
    func backgroundOpenRefusesOurOwnProcess(late: Bool) {
        final class UnexpectedPost: EventPoster {
            func post(_ e: OSEvent, to target: PostTarget) throws {
                Issue.record("Input reached the event fallback")
                throw PostError.noPostAccess
            }
        }
        let e = Executor(mode: .background, poster: UnexpectedPost())
        e.preferAX = false
        e.resolveOpen = { _ in .app(path: "/tmp/StarDive.app") }
        e.performOpen = { _, _ in nil }
        let own = ProcessInfo.processInfo.processIdentifier
        var ready = !late
        e.runningPID = { _ in ready ? own : nil }
        #expect(e.execute(.open(target: "StarDive"), mapping: nil).ok)
        ready = true
        for cmd in [Command.press(keys: ["cmd", ","]), .type(text: "hello")] {
            let result = e.execute(cmd, mapping: nil)
            #expect(!result.ok && result.via == "none" && result.error?.hasPrefix("bad_command: ") == true)
            #expect(result.error?.contains("StarDive") == true)
            #expect(e.lastPID == own)  // No fallback to another app for the next key.
        }
        #expect(e.postedCount == 0 && e.held.isEmpty)
    }

    @MainActor @Test func ownAXHitDoesNotFallBackToClick() {
        let poster = RecordingPoster()
        let e = Executor(mode: .background, poster: poster)
        let own = AXNode.application(pid: ProcessInfo.processInfo.processIdentifier)
        let result = e.axClick(own, planned: [], cursor: .zero)
        #expect(result?.ok == false && result?.via == "none")
        #expect(poster.log.isEmpty)
    }

    @MainActor @Test func refusingOwnAXReleasesOnlyThePreviousTargetsKeys() {
        let poster = RecordingPoster()
        let e = Executor(mode: .background, poster: poster)
        let own = AXNode.application(pid: ProcessInfo.processInfo.processIdentifier)
        let previous = own.pid + 1
        e.lastPID = previous
        e.held.keys = ["shift"]
        let result = e.axClick(own, planned: [], cursor: .zero)
        #expect(result?.error == "target_changed" && e.held.isEmpty)
        #expect(poster.log.count == 1 && poster.log.first?.0.kind == .keyUp)
        #expect(poster.log.first?.1 == .process(previous))
        #expect(e.releaseAll().isEmpty && poster.log.count == 1)
    }

    @Test func webAndDraftUseOnlyTheWorkspace() throws {
        let opens = Opens()
        for (address, kind) in [("https://example.com", "url"), ("http://example.com/a", "url"),
                                ("mailto:a@example.com?subject=Hi%20there", "draft")] {
            let url = try #require(URL(string: address))
            let count = opens.calls.count
            let dry = executor(.dryRun, opens: opens).execute(.open(target: address), mapping: nil)
            #expect(dry.ok && dry.observed["open"] == kind && opens.calls.count == count)
            let guide = executor(.guide, opens: opens).execute(.open(target: address), mapping: nil)
            #expect(!guide.ok && opens.calls.count == count)
            let drive = executor(.drive, opens: opens)
            let result = drive.execute(.open(target: address), mapping: nil)
            #expect(result.ok && opens.calls.count == count + 1 && drive.postedCount == 0)
            #expect(opens.calls.last?.0 == .link(url: url, browser: nil))
            #expect(opens.calls.last?.1 == true)
        }
    }

    @Test func backgroundLinksRouteToTheHandlerWithoutActivatingIt() {
        let opens = Opens()
        let e = executor(.background, opens: opens)
        e.defaultHandler = { _ in URL(fileURLWithPath: "/Applications/Browser.app") }
        e.runningPID = { $0 == "/Applications/Browser.app" ? 4242 : nil }
        #expect(e.execute(.open(target: "https://example.com"), mapping: nil).ok)
        #expect(e.lastPID == 4242 && opens.calls.first?.1 == false)
    }

    @Test func privateLinksRequireTheBoundBrowser() throws {
        let opens = Opens()
        let e = executor(.drive, target: "Test Browser", opens: opens)
        // A remembered browser cannot replace an explicit binding, even if the binding is unavailable.
        e.taskOpens = .init(lastApp: URL(fileURLWithPath: "/Fixture/Other.app", isDirectory: false))
        e.isBrowser = { _, _ in true }
        let url = try #require(URL(string: "https://example.com"))
        let command = Command.open(target: url.absoluteString)
        #expect(e.execute(command, mapping: nil).error == "off_target_app")
        let browser = URL(fileURLWithPath: "/Applications/Test Browser.app")
        e.targetBrowser = { browser }
        #expect(e.execute(.open(target: "mailto:a@example.com"), mapping: nil).error == "off_target_app")
        #expect(opens.calls.isEmpty)
        #expect(e.execute(command, mapping: nil).ok)
        #expect(opens.calls.first?.0 == .link(url: url, browser: browser))
    }

    @Test func webLinksOpenInTheBrowserTheTaskOpened() throws {
        let opens = Opens()
        let e = executor(.drive, opens: opens)
        // Foundation adds a trailing slash when the application bundle exists on this Mac.
        let safari = URL(fileURLWithPath: "/Applications/Safari.app")
        e.taskOpens = .init()
        e.runningPID = { _ in nil }
        e.isBrowser = { app, _ in app.lastPathComponent == "Safari.app" }
        let page = try #require(URL(string: "https://example.com/guide"))
        // No browser opened in this task: the default browser.
        #expect(e.execute(.open(target: page.absoluteString), mapping: nil).ok)
        #expect(opens.calls.last?.0 == .link(url: page, browser: nil))
        // open "Safari", then the page: Safari.
        #expect(e.execute(.open(target: "Safari"), mapping: nil).ok)
        #expect(e.execute(.open(target: page.absoluteString), mapping: nil).ok)
        #expect(opens.calls.last?.0 == .link(url: page, browser: safari))
        // Mail links keep their handler.
        let mail = try #require(URL(string: "mailto:a@example.com"))
        #expect(e.execute(.open(target: mail.absoluteString), mapping: nil).ok)
        #expect(opens.calls.last?.0 == .link(url: mail, browser: nil))
        // Opening a non-browser or leaving the task restores the default.
        #expect(e.execute(.open(target: "FixtureApp"), mapping: nil).ok)
        #expect(e.execute(.open(target: page.absoluteString), mapping: nil).ok)
        #expect(opens.calls.last?.0 == .link(url: page, browser: nil))
        #expect(e.execute(.open(target: "Safari"), mapping: nil).ok)
        e.taskOpens = nil
        #expect(e.execute(.open(target: page.absoluteString), mapping: nil).ok)
        #expect(opens.calls.last?.0 == .link(url: page, browser: nil))
    }

    @MainActor @Test(arguments: ["done", "stopped", "queued"])
    func webLinksFollowOnlyTheActiveTask(end: String) throws {
        var config = SessionConfig()
        config.mode = .drive
        config.captureEnabled = false
        config.inputTap = false
        config.sendsMicrophone = false
        let session = ClientSession(config: config)
        let browser = URL(fileURLWithPath: "/Fixture/Browser.app", isDirectory: false)
        let page = try #require(URL(string: "https://example.com/page"))
        let opens = Opens()
        let executor = session.executor
        executor.resolveOpen = { $0 == "Browser" ? .app(path: browser.path) : nil }
        executor.isBrowser = { app, _ in app == browser }
        executor.runningPID = { _ in nil }
        executor.performOpen = { target, activate in
            opens.calls.append((target, activate))
            return nil
        }

        func update(_ id: JSONValue, _ state: JSONValue = "active") {
            session.handle(Envelope(type: EventType.taskUpdated, ts: session.clock.now(),
                                    data: ["task_id": id, "state": state, "title": "Open the page"]))
        }
        func open(_ name: String) throws {
            // Run behind the session's queued reset, without sleeping or opening a connection.
            let ok = session.work.sync { executor.execute(.open(target: name), mapping: nil).ok }
            try #require(ok)
        }

        update(7)
        try open("Browser")
        update("7")  // Same task, even if the server switched ID representation.
        update(8, "done")  // Another task ending cannot clear this one.
        try open(page.absoluteString)
        #expect(opens.calls.last?.0 == .link(url: page, browser: browser))

        update(7, .string(end))
        try open(page.absoluteString)
        #expect(opens.calls.last?.0 == .link(url: page, browser: nil))
        try open("Browser")  // Direct commands need not have a task.
        try open(page.absoluteString)
        #expect(opens.calls.last?.0 == .link(url: page, browser: nil))

        update("7")  // Reactivating the same ID starts a fresh run.
        try open(page.absoluteString)
        #expect(opens.calls.last?.0 == .link(url: page, browser: nil))
        try open("Browser")
        update(8)  // Same title, different task.
        try open(page.absoluteString)
        #expect(opens.calls.last?.0 == .link(url: page, browser: nil))
        #expect(opens.calls.count == 8 && executor.postedCount == 0)
    }

    @Test func invalidLinksNeverReachTheWorkspace() {
        let opens = Opens()
        let e = executor(.drive, opens: opens)
        for address in ["file:///tmp/test", "custom:hello", "ftp://example.com"] {
            #expect(e.execute(.open(target: address), mapping: nil).error == "open_scheme_refused")
        }
        for address in ["https:///missing", "http://user@example.com", "mailto:a@example.com?attach=example",
                        "mailto:a@example.com?subject=x%0Aheader", "https://example.com/%00"] {
            #expect(e.execute(.open(target: address), mapping: nil).error == "open_invalid_url")
        }
        #expect(opens.calls.isEmpty)
    }

    /// Release-lead check (#134): only http, https and mailto reach the
    /// workspace. Anything that names another handler, a file or a script is
    /// refused here too, whatever the brain sent, in every acting mode.
    @Test func mustDenySchemesNeverReachTheWorkspace() {
        let opens = Opens()
        let refused = [
            "file:///Applications/Calculator.app", "FILE:///etc/passwd", "javascript:alert(1)",
            "JavaScript:alert(document.cookie)", "data:text/html,hello", "vbscript:msgbox(1)",
            "ssh://user@example.org", "smb://server/share", "afp://server/share", "vnc://example.org",
            "tel:+15555550100", "facetime:someone@example.org",
            "x-apple.systempreferences:com.apple.preference.security", "itms-apps://apps.apple.com/app/id1",
            "vscode://file/tmp/run.sh", "shortcuts://run-shortcut?name=Anything", "terminal:ls",
        ]
        for mode in [InputMode.drive, .background] {
            let e = executor(mode, opens: opens)
            for address in refused {
                #expect(e.execute(.open(target: address), mapping: nil).error == "open_scheme_refused", "\(address)")
            }
            for address in ["mailto:a@example.org?cc=b@example.org", "mailto:a@example.org,b@example.org",
                            "https://example.org/%E2%80%AEfdp.exe", "https://user:secret@example.org"] {
                #expect(e.execute(.open(target: address), mapping: nil).error == "open_invalid_url", "\(address)")
            }
        }
        #expect(opens.calls.isEmpty)
    }

    @Test func openFollowsTheMode() {
        let opens = Opens()
        // Dry-run resolves and reports, opens nothing.
        var out = executor(.dryRun, opens: opens).execute(.open(target: "Safari"), mapping: nil)
        #expect(out.ok && out.via == "dry-run" && out.observed["open"] == "app" && out.planned.isEmpty)
        #expect(opens.calls.isEmpty)
        // Background opens without bringing it forward; drive brings it forward.
        out = executor(.background, opens: opens).execute(.open(target: "Safari"), mapping: nil)
        #expect(out.ok && out.via == "workspace")
        out = executor(.drive, opens: opens).execute(.open(target: "downloads"), mapping: nil)
        #expect(out.ok && out.observed["open"] == "folder")
        #expect(opens.calls.map(\.1) == [false, true])
        // Not found, in every mode, and no event is ever posted (Guide refuses
        // before it even looks the name up).
        for mode in InputMode.allCases {
            let e = executor(mode, opens: opens)
            let miss = e.execute(.open(target: "Nonexistent"), mapping: nil)
            #expect(!miss.ok && miss.error == (mode == .guide ? Executor.guideRefusal : "open_not_found") && e.postedCount == 0)
        }
        #expect(opens.calls.count == 2)
    }

    /// Background mode stopped on step 1 with `no_target_app`: `open "Safari"`
    /// opened it without bringing it forward, and the next key had nowhere to
    /// go. The app just opened now receives keys and typing.
    @Test func afterABackgroundOpenKeysGoToThatApp() {
        let opens = Opens()
        let e = executor(.background, opens: opens)
        e.runningPID = { $0 == "/Applications/Safari.app" ? 4242 : nil }
        #expect(e.lastPID == nil)
        #expect(e.execute(.open(target: "Safari"), mapping: nil).ok)
        #expect(e.lastPID == 4242 && e.targetPID(at: nil) == 4242)
        // A folder opens in Finder and names no app to type into.
        #expect(e.execute(.open(target: "downloads"), mapping: nil).ok)
        #expect(e.lastPID == 4242)
        // An app not in the running list yet (still launching): keys wait for
        // it and never go to the app used before (see the test below).
        e.runningPID = { _ in nil }
        e.launchWait = 0.1
        #expect(e.execute(.open(target: "Safari"), mapping: nil).ok && e.lastPID == nil)
        #expect(e.launchingPath == "/Applications/Safari.app" && e.targetPID(at: nil) == nil)
        // Dry-run and drive never retarget this way.
        for mode in [InputMode.dryRun, .drive] {
            let other = executor(mode, opens: opens)
            other.runningPID = { _ in 4242 }
            #expect(other.execute(.open(target: "Safari"), mapping: nil).ok && other.lastPID == nil)
        }
    }

    /// Status ticks must leave a pending launch for the next input command.
    /// Count lookups so the regression doesn't depend on machine speed.
    @Test func reportingStateLeavesTheLaunchForTheNextKey() throws {
        let e = Executor(mode: .background, poster: RecordingPoster())
        let path = "/Fixture/Browser.app"
        e.resolveOpen = { _ in .app(path: path) }
        e.performOpen = { _, _ in nil }
        e.launchWait = 0
        var lookups = 0
        var running: pid_t?
        e.runningPID = { _ in
            lookups += 1
            return running
        }
        try #require(e.execute(.open(target: "Browser"), mapping: nil).ok)
        try #require(lookups == 1 && e.launchingPath == path)
        func report() -> String? {
            ClientSession.reportedBundle("fixture.front", frontPID: 4343,
                                         keysPID: e.targetPID(at: nil, waitForLaunch: false))
        }
        #expect(report() == nil)
        #expect(lookups == 1)
        // A missed key lookup keeps the path, even if the app appears before the next report.
        #expect(e.targetPID(at: nil) == nil)
        #expect(lookups == 2 && e.launchingPath == path && e.lastPID == nil)
        running = 4343
        #expect(report() == nil)
        #expect(lookups == 2 && e.launchingPath == path && e.lastPID == nil)
        #expect(e.targetPID(at: nil) == 4343)
        #expect(lookups == 3 && e.launchingPath == nil && e.lastPID == 4343)
        #expect(report() == "fixture.front")
        #expect(lookups == 3 && e.postedCount == 0)
    }

    /// Public benchmark: "open calculator and add 2 and 2" typed into Finder.
    /// In Background, `open` launched Calculator without bringing it forward,
    /// and NSWorkspace's running list (updated on the main run loop) did not
    /// show it yet when the open returned, so the `type` that followed went to
    /// the app in front. Now the keys wait for the launched app; if it never
    /// shows up, they are refused, never sent to another app.
    @Test func keysAfterABackgroundLaunchWaitForThatApp() {
        let opens = Opens()
        let poster = RecordingPoster()
        let e = Executor(mode: .background, poster: poster)
        e.preferAX = false
        e.resolveOpen = { _ in .app(path: "/System/Applications/Calculator.app") }
        e.performOpen = { t, activate in opens.calls.append((t, activate)); return nil }
        var looks = 0
        e.runningPID = { path in
            looks += 1
            return path == "/System/Applications/Calculator.app" && looks > 3 ? 4343 : nil
        }
        #expect(e.execute(.open(target: "Calculator"), mapping: nil).ok)
        #expect(opens.calls.first?.1 == false)  // Background: not brought forward
        #expect(e.lastPID == nil && e.launchingPath == "/System/Applications/Calculator.app")
        let typed = e.execute(.type(text: "2+2="), mapping: nil)
        #expect(typed.ok && typed.via == "pid-events")
        #expect(!poster.log.isEmpty && poster.log.allSatisfy { $0.1 == .process(4343) })
        #expect(e.lastPID == 4343 && e.launchingPath == nil)

        // Never shows up: nothing is typed anywhere.
        let never = Executor(mode: .background, poster: RecordingPoster())
        never.preferAX = false
        never.launchWait = 0.1
        never.resolveOpen = { _ in .app(path: "/System/Applications/Calculator.app") }
        never.performOpen = { _, _ in nil }
        never.runningPID = { _ in nil }
        #expect(never.execute(.open(target: "Calculator"), mapping: nil).ok)
        let refused = never.execute(.press(keys: ["7"]), mapping: nil)
        #expect(!refused.ok && refused.error == "no_target_app" && never.postedCount == 0)
    }

    @Test(arguments: [pid_t(-1), pid_t(0)])
    func anInvalidLaunchPIDIsNotAKeyboardTarget(_ invalid: pid_t) throws {
        let e = Executor(mode: .background, poster: RecordingPoster())
        e.resolveOpen = { _ in .app(path: "/Fixture/Notes.app") }
        e.performOpen = { _, _ in nil }
        e.launchWait = 0
        for first in [invalid, nil] {
            var pid = first
            e.runningPID = { _ in pid }
            try #require(e.execute(.open(target: "Notes"), mapping: nil).ok)
            pid = invalid
            #expect(e.targetPID(at: nil) == nil)
            #expect(e.postedCount == 0)
        }
    }

    /// Demo parity: "take a screenshot of just the board, now paste that under
    /// the poem". `copy X Y W H` puts the picture the brain cut from the frame
    /// on the clipboard; nothing else is posted.
    @Test func copyPutsThePictureOnTheClipboardOnlyWhenActing() {
        let png = Data([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 1, 2, 3])
        #expect(CommandParser.parse("copy 10 20 300 200", width: 1280, height: 800)?.command == .copyRegion(x: 10, y: 20, w: 300, h: 200))
        for bad in ["copy 10 20 4 200", "copy 10 20", "copy 5000 20 300 200"] {
            #expect(CommandParser.parse(bad, width: 1280, height: 800)?.command == nil, "\(bad)")
        }
        let cmd = Command.copyRegion(x: 10, y: 20, w: 300, h: 200)
        #expect(cmd.isMutating && !cmd.isGuideSafe && !cmd.isShow && cmd.point == nil)
        for mode in InputMode.allCases {
            let e = Executor(mode: mode, targetApp: nil)
            var written: [Data] = []
            e.writeClipboard = { written.append($0); return true }
            let out = e.copyPicture(png)
            switch mode {
            case .guide:
                #expect(!out.ok && out.error == Executor.guideRefusal && written.isEmpty)
            case .dryRun:
                #expect(out.ok && out.via == "dry-run" && written.isEmpty)
            case .background, .drive:
                #expect(out.ok && out.via == "clipboard" && written == [png])
            }
            #expect(e.postedCount == 0)
            // No picture, or something that is not a PNG, never touches the clipboard.
            if mode != .guide {
                #expect(e.copyPicture(nil).error == "bad_command: copy came without a picture")
                #expect(e.copyPicture(Data("<html>".utf8)).error == "bad_command: copy came without a picture")
                #expect(e.execute(cmd, mapping: nil).ok == false)
            }
            #expect(written.count <= 1)
        }
        let failing = Executor(mode: .background, targetApp: nil)
        failing.writeClipboard = { _ in false }
        #expect(failing.copyPicture(png).error == "copy_failed")
        // The wire command carries the picture.
        let wire = try? JSONDecoder().decode(WireCommand.self, from: Data(#"{"cmd_id":"c_1","line":"copy 1 2 30 40","image":{"png":"iVBORw0KGgo=","width":30,"height":40}}"#.utf8))
        #expect(wire?.image?.png == "iVBORw0KGgo=" && wire?.image?.width == 30)
    }

    @Test func aTargetAppSessionOpensOnlyItsTarget() {
        let opens = Opens()
        let e = executor(.drive, target: "FixtureApp", opens: opens)
        #expect(e.execute(.open(target: "Safari"), mapping: nil).error == "off_target_app")
        #expect(e.execute(.open(target: "downloads"), mapping: nil).error == "off_target_app")
        #expect(e.execute(.open(target: "FixtureApp"), mapping: nil).ok)
        #expect(opens.calls.count == 1)
    }

    @Test func instantLinesParseOnTheClient() {
        // The lines src/freefall/instant.py sends.
        for line in ["scroll 64 48 0 360", "press control+tab", "press control+shift+tab", "press cmd+=", "press cmd+-",
                     "press cmd+t", "click 20 20", "click 20 20 right", "double 20 20", "type \"hi\"", "open \"Safari\""] {
            #expect(CommandParser.parse(line, width: 128, height: 96)?.command != nil, "\(line)")
        }
        // Dry-run plans the scroll as OS events without posting any.
        let e = Executor(mode: .dryRun)
        let m = Mapping(shotW: 128, shotH: 96, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 64, heightPt: 48, scale: 2))
        let t0 = Date()
        let out = e.execute(CommandParser.parse("scroll 64 48 0 360")!.command!, mapping: m)
        #expect(out.ok && out.planned.contains { $0.kind == .scroll && $0.dy == -9 })
        #expect(Date().timeIntervalSince(t0) < 0.05)
    }

    @Test func takeoverUsesTheToleranceInDriveAndDryRunOnly() {
        var c = SessionConfig()
        #expect(c.pointerTolerance == .standard && c.takeoverTolerance == .standard)
        c.pointerTolerance = .assistive
        for (mode, want) in [(InputMode.drive, PointerTolerance.assistive), (.dryRun, .assistive), (.background, .standard)] {
            c.mode = mode
            #expect(c.takeoverTolerance == want)
        }
        let tap = UserInputTap(clock: SessionClock())
        tap.agentBusy = { true }
        tap.tolerance = .assistive
        #expect(tap.arbiter.minTravel == 48 && tap.arbiter.moveWindow == 0.5)
        tap.tolerance = .standard
        #expect(tap.arbiter.minTravel == 0 && tap.arbiter.moveWindow == 0.25 && tap.arbiter.moveThreshold == 3)
    }

    @Test func tapReadsThePointerLocation() {
        // A synthetic CGEvent, never posted.
        let ev = CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: CGPoint(x: 120, y: 80), mouseButton: .left)!
        let o = UserInputTap.observe(.mouseMoved, ev, time: 1)
        #expect(o?.kind == .mouseMove && o?.x == 120 && o?.y == 80)
        let key = CGEvent(keyboardEventSource: nil, virtualKey: 0, keyDown: true)!
        #expect(UserInputTap.observe(.keyDown, key, time: 1)?.x == nil)
    }
}
