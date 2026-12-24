import AppKit
import SwiftUI
import Testing
import FreefallClient
import FreefallCore
@testable import FreefallApp

/// Resize the same NSHostingView across each presentation. The island itself
/// stays small even with many steps, an unbroken reply or a long approval.
@MainActor
@Test func islandFitsTheDesktopAndScrollsLongContentInsideIt() async throws {
    _ = NSApplication.shared
    let state = onboardingState()
    state.onboarded = true
    state.status = .connected
    state.tasks = []
    let session = IslandSession(state: state)
    let view = NSHostingView(rootView: AgentIsland(session: session))
    let window = NSWindow(contentRect: NSRect(x: -20000, y: -20000, width: 486, height: 210),
                          styleMask: [.borderless], backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    window.contentView = view
    defer { window.contentView = nil; window.close() }
    func scroller(_ node: NSView) -> NSScrollView? {
        if let scroll = node as? NSScrollView { return scroll }
        return node.subviews.compactMap(scroller).first
    }
    func check(_ expected: IslandPhase, scroll: Bool = false) async throws {
        session.refresh()
        #expect(session.phase == expected)
        let size = session.size
        let visible = CGRect(x: -720, y: 22, width: 720, height: 455)
        let frame = IslandPanel.position(size: size, visible: visible)
        #expect(visible.contains(frame) && frame.midX == visible.midX)
        window.setContentSize(size)
        try await Task.sleep(for: .milliseconds(35))
        view.layoutSubtreeIfNeeded()
        #expect(view.fittingSize == size)
        if scroll {
            let inside = try #require(scroller(view))
            let doc = try #require(inside.documentView)
            #expect(doc.frame.height > inside.contentSize.height)
            doc.scrollToVisible(CGRect(x: 0, y: doc.frame.maxY - 1, width: 1, height: 1))
            #expect(inside.documentVisibleRect.maxY >= doc.frame.maxY - 1)
        }
    }
    session.invite()
    try await check(.invitation)
    session.send(.invoke)
    try await check(.ready)
    state.live = true
    state.liveReady = true
    try await check(.listening)
    state.live = false
    state.label = .thinking
    try await check(.processing)
    var task = TaskRecord(id: "1", title: "Long test", state: "active", started: Date(), mode: "background")
    task.steps = (0..<60).map { Step(id: String($0), line: "test", text: "Step \($0)", status: .done) }
    state.tasks = [task]
    try await check(.working)
    let long = String(repeating: "Review this long sentence before deciding. ", count: 90)
    state.overlay.model.requestConfirm(id: "1", summary: long, countdown: 10)
    try await check(.approval, scroll: true)
    state.overlay.model.answerConfirm(false)
    state.label = .idle
    state.tasks[0].state = "done"
    try await check(.finished)
    state.showAnswer(long)
    try await check(.reply, scroll: true)
    session.send(.dismiss)
    try await check(.hidden)
}

@MainActor
@Test func typingAndReviewingSettingsMustNotWaitOnAKeychainPrompt() {
    _ = NSApplication.shared
    let state = onboardingState()
    state.onboarded = true
    state.autoStartBrain = true
    state.tasks = []
    state.quietSessions = false
    state.status = .connecting
    var checks = 0
    state.keyIsSaved = { _ in checks += 1; return true }
    state.recordReadiness = { _ in }
    let session = IslandSession(state: state)
    let view = NSHostingView(rootView: AgentIsland(session: session))
    session.send(.invoke)
    #expect(view.fittingSize == session.size)
    session.send(.edit)
    #expect(session.phase == .typing)
    // Each host lays out synchronously without a visible key window.
    let editor = NSHostingView(rootView: AgentIsland(session: session))
    #expect(editor.fittingSize == IslandPhase.typing.size)
    session.send(.dismiss)
    #expect(session.phase == .hidden)
    state.recordStatus(.init(screenRecording: false, accessibility: false, microphone: .notAsked))
    let settings = SettingsView(state: state)
    #expect(settings.savedKeyStatus == nil)
    #expect(checks == 0)
    state.status = .connected
    #expect(settings.savedKeyStatus == true)
    #expect(checks == 1)
}

@MainActor
@Test func islandSupportsSystemScreenshotsWithoutSharingWithTheModel() {
    _ = NSApplication.shared
    let state = onboardingState()
    let panel = IslandPanel(session: IslandSession(state: state, preview: .ready))
    defer { panel.close() }
    #expect(panel.sharingType == .readOnly)
    #expect(!state.letModelSeeFreefall)
    #expect(!state.drawingsVisible)
    let filter = OwnWindowFilter.choose(includeOwn: state.letModelSeeFreefall,
                                        drawVisible: state.drawingsVisible, drawWindows: [])
    #expect(!filter.shows(UInt32(panel.windowNumber), isOurs: true))
}
