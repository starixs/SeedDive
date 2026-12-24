import AppKit
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite struct AXSearchTests {
    @MainActor @Test(arguments: ["screen", "app", "idle", "stopping"])
    func livePointerReports(_ mode: String) {
        checkLivePointer(mode, provider: LiveProviders.qwenDirect)
    }

    @MainActor @Test(arguments: ["screen", "app", "stopping"])
    func raixisSkydivePointer(_ mode: String) {
        checkLivePointer(mode, provider: LiveProviders.raixisSkydive)
    }

    @MainActor private func checkLivePointer(_ mode: String, provider: String) {
        var config = SessionConfig()
        config.captureEnabled = false
        config.captureMode = mode == "app" ? .app : .screen
        let session = ClientSession(config: config)
        if mode != "idle" {
            session.startLive(provider: provider)
            session.handle(Envelope(type: EventType.liveState, ts: 0,
                                    data: ["on": true, "provider": .string(provider)]))
        }
        if mode == "stopping" { session.stopLive() }
        var xs = [Double]()
        session.connection.sentTap = { env in
            if env.type == EventType.clientState, let state = try? env.payload(ClientState.self) {
                xs.append(state.pointer.x)
            }
        }
        func observe(_ x: Double, _ now: Double) {
            let state = ClientState(held: [], frontmostApp: "Fixture", pointerX: x.rounded(), pointerY: 400)
            session.sendState(state, pointer: CGPoint(x: x, y: 400), at: now, focusApp: nil)
        }
        observe(-20, 0)
        observe(20, 0.5) // same coarse cell, different display
        observe(20, 1)
        observe(20, 1.5) // still pointing: refresh before the two-second expiry
        observe(-0.5, 2)
        observe(0, 2.5)
        if mode == "screen" {
            #expect(xs == [-20, 20, 20, -0.5, 0])
        } else {
            #expect(xs == [-20])
        }
    }

    @Test(arguments: ["AXButton", "AXSecureTextField"])
    func restingOnAButtonOrSecureFieldDoesNotRepeatReportsOrProcessLookups(_ role: String) {
        var reports = ClientStateReports()
        let id = "c_000000000001"
        let app = ProcessIdentity(pid: 42, startSec: 1, startUsec: 0)
        let state = ClientState(held: [], frontmostApp: "Fixture", pointerX: 0, pointerY: 0,
                                axFocus: (role, "Submit"), focusAfterCmd: id)
        reports.finished(id, at: 1)
        reports.last = state
        reports.read(started: 3, app: app)
        let sent = reports.shouldSend(state, focusApp: app)
        #expect(!sent)
        #expect(!reports.needsIdentity(at: 4))
    }

    @Test(arguments: ["AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"])
    func aStableTextFieldGetsOneSettledFocusReport(_ role: String) {
        let id = "c_000000000001"
        let field = ClientState(held: [], frontmostApp: "Fixture", pointerX: 0, pointerY: 0,
                                axFocus: (role, "Name"), focusAfterCmd: id)
        var reports = ClientStateReports()
        let app = ProcessIdentity(pid: 42, startSec: 1, startUsec: 0)
        func sends() -> Bool { reports.shouldSend(field, focusApp: app) }
        reports.finished(id, at: 10)
        reports.read(started: 10.2, app: app)
        #expect(sends())  // first change
        #expect(!sends())  // no new read
        reports.read(started: 11.1, app: app)  // even if this read finishes late
        #expect(!sends())
        reports.read(started: 11.3, app: app)
        #expect(sends())
        reports.read(started: 12, app: app)
        #expect(!sends())
    }

    @Test func focusRefreshNeedsTheSameCommandAndApp() {
        var reports = ClientStateReports()
        let id = "c_000000000002"
        reports.finished(id, at: 1)
        var state = ClientState(held: [], frontmostApp: "Fixture", pointerX: 0, pointerY: 0,
                                axFocus: ("AXTextArea", "Body"), focusAfterCmd: "c_000000000001")
        let app = ProcessIdentity(pid: 42, startSec: 1, startUsec: 0)
        let reused = ProcessIdentity(pid: 42, startSec: 2, startUsec: 0)
        func sends(_ current: ProcessIdentity?) -> Bool { reports.shouldSend(state, focusApp: current) }
        #expect(sends(app))
        reports.read(started: 3, app: app)
        #expect(!sends(app))
        state.ax_focus?.after_cmd = id
        #expect(sends(app))
        reports.read(started: 4, app: app)
        #expect(!sends(reused))
        #expect(!sends(app))
        reports.read(started: 5, app: app)
        #expect(!sends(nil))
        reports.read(started: 6, app: app)
        #expect(sends(app))
        state.ax_focus = nil
        #expect(sends(app))
    }

    @Test func targetSetButNotFoundReadsNoApp() {
        // Whatever app is frontmost, a missing target never falls back to it.
        let missing = "freefall-no-such-app-\(UUID().uuidString)"
        #expect(AXSearch.app(target: missing) == nil)
        let m = Mapping(shotW: 1280, shotH: 831, display: DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1512, heightPt: 982, scale: 2))
        let (name, els) = AXSearch.elements(of: AXSearch.app(target: missing), mapping: m)
        #expect(name == nil && els.isEmpty)
        #expect(AXSearch.windowRects(of: AXSearch.app(target: missing), mapping: m).isEmpty)
    }

    @Test func boundTargetThatExitedReadsNoApp() throws {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sleep")
        p.arguments = ["5"]
        try p.run()
        let id = try #require(ProcessIdentity.of(p.processIdentifier))
        // A command-line process is no NSRunningApplication, so nil is fine
        // here; it must never be some other process.
        let alive = AXSearch.app(target: "sleep", bound: id)
        #expect(alive == nil || alive?.processIdentifier == p.processIdentifier)
        p.terminate()
        p.waitUntilExit()
        #expect(AXSearch.app(target: "sleep", bound: id) == nil)  // never another process, never the frontmost app
    }

    @Test func boundTargetWinsOverName() throws {
        let me = ProcessInfo.processInfo.processIdentifier
        let id = try #require(ProcessIdentity.of(me))
        // The name points at Finder; only the bound instance (or nothing, as
        // the test runner is no GUI app) may be read, never Finder.
        let a = AXSearch.app(target: "Finder", bound: id)
        #expect(a == nil || a?.processIdentifier == me)
        #expect(a?.bundleIdentifier != "com.apple.finder")
    }

    @Test(arguments: [pid_t(-1), pid_t(0)])
    func missingPIDsDoNotEstablishTheFrontmostApp(_ pid: pid_t) {
        #expect(ClientSession.reportedFrontmost(name: "Fixture", pid: pid, hasTarget: true, targetPID: pid) == nil)
        #expect(ClientSession.reportedBundle("fixture.app", frontPID: pid, keysPID: pid) == nil)
    }

    @Test func stateReportsNoOtherFrontmostAppWhileATargetIsSet() {
        #expect(ClientSession.reportedFrontmost(name: "Mail", pid: 10, hasTarget: true, targetPID: 20) == nil)
        #expect(ClientSession.reportedFrontmost(name: "Mail", pid: 10, hasTarget: true, targetPID: nil) == nil)
        #expect(ClientSession.reportedFrontmost(name: "FixtureApp", pid: 20, hasTarget: true, targetPID: 20) == "FixtureApp")
        #expect(ClientSession.reportedFrontmost(name: "Mail", pid: 10, hasTarget: false, targetPID: nil) == "Mail")
    }

    /// Dev #353 review: in Background mode keys go to the app last acted on.
    /// The bundle id is sent only while that app is the one in front.
    @Test func theBundleIdIsSentOnlyWhileKeysGoToTheAppInFront() {
        let notes = "com.apple.Notes"
        #expect(ClientSession.reportedBundle(notes, frontPID: 10, keysPID: 10) == notes)
        #expect(ClientSession.reportedBundle(notes, frontPID: 10, keysPID: 20) == nil)  // keys go to a chat app behind
        #expect(ClientSession.reportedBundle(notes, frontPID: 10, keysPID: nil) == nil)
        #expect(ClientSession.reportedBundle(notes, frontPID: nil, keysPID: 10) == nil)
        #expect(ClientSession.reportedBundle(nil, frontPID: 10, keysPID: 10) == nil)
        #expect(ClientSession.reportedBundle(String(repeating: "a", count: 256), frontPID: 10, keysPID: 10) == nil)
        #expect(ClientSession.reportedBundle(String(repeating: "a", count: 255), frontPID: 10, keysPID: 10) != nil)
    }

    @Test func aSearchFieldIsReportedByItsSubroleNeverByItsLabel() {
        #expect(AXSearch.reportedRole(role: "AXTextField", subrole: "AXSearchField") == "AXSearchField")
        #expect(AXSearch.reportedRole(role: "AXTextField", subrole: "") == "AXTextField")
        #expect(AXSearch.reportedRole(role: "AXTextArea", subrole: "AXSearchField") == "AXTextArea")
        #expect(AXSearch.reportedRole(role: "AXButton", subrole: "AXSearchField") == "AXButton")
    }

    @Test func secureFieldsAreNeverListed() {
        #expect(AXSearch.isSecure(role: "AXTextField", subrole: "AXSecureTextField"))
        #expect(AXSearch.isSecure(role: "AXComboBox", subrole: "AXSecureTextField"))
        #expect(AXSearch.isSecure(role: "AXSecureTextField", subrole: ""))
        #expect(!AXSearch.isSecure(role: "AXTextField", subrole: ""))
    }
}
