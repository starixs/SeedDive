import AppKit
import FreefallClient
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@Suite(.serialized) struct SeedDropdownTests {
    @Test func displayResolvesSelectionTriggerTitleFallbackAndPlaceholder() {
        let options = [
            SeedSelectOption("ark", title: "锐识 Dive 模型"),
            SeedSelectOption("key", title: "OPENAI_API_KEY", monospaced: true),
            SeedSelectOption("local", title: "SenseVoice Small", triggerTitle: "SenseVoice", detail: "本机转写"),
        ]

        let matched = SeedSelectModel.resolveDisplay(options: options, selection: "local", placeholder: "请选择")
        #expect(matched == SeedSelectDisplay(text: "SenseVoice", isPlaceholder: false, isMonospaced: false))

        let mono = SeedSelectModel.resolveDisplay(options: options, selection: "key", placeholder: "请选择")
        #expect(mono == SeedSelectDisplay(text: "OPENAI_API_KEY", isPlaceholder: false, isMonospaced: true))

        let placeholder = SeedSelectModel.resolveDisplay(options: options, selection: "", placeholder: "选择正在运行的应用")
        #expect(placeholder == SeedSelectDisplay(text: "选择正在运行的应用", isPlaceholder: true, isMonospaced: false))

        let fallback = SeedSelectModel.resolveDisplay(options: options, selection: "custom", placeholder: "请选择", fallback: "自定义模型")
        #expect(fallback == SeedSelectDisplay(text: "自定义模型", isPlaceholder: false, isMonospaced: false))
    }

    @Test func filterMatchesTitleDetailAndTriggerCaseInsensitively() {
        let options = [
            SeedSelectOption("notes", title: "备忘录"),
            SeedSelectOption("wechat", title: "微信"),
            SeedSelectOption("safari", title: "Safari 浏览器"),
            SeedSelectOption("sv", title: "SenseVoice Small", triggerTitle: "SenseVoice", detail: "本机转写"),
        ]

        #expect(SeedSelectModel.filter(options, query: "   ").count == 4)
        #expect(SeedSelectModel.filter(options, query: "safari").map(\.value) == ["safari"])
        #expect(SeedSelectModel.filter(options, query: "本机").map(\.value) == ["sv"])
        #expect(SeedSelectModel.filter(options, query: "微信").map(\.value) == ["wechat"])
        #expect(SeedSelectModel.filter(options, query: "不存在").isEmpty)
    }

    @Test func keyboardNavigationSkipsDisabledAndWrapsCleanly() {
        let options = [
            SeedSelectOption("a", title: "Alpha", isDisabled: true),
            SeedSelectOption("b", title: "Beta"),
            SeedSelectOption("c", title: "Gamma", isDisabled: true),
            SeedSelectOption("d", title: "Delta"),
        ]

        #expect(SeedSelectModel.initialHighlight(in: options, selection: "d") == 3)
        #expect(SeedSelectModel.initialHighlight(in: options, selection: "a") == 1)
        #expect(SeedSelectModel.initialHighlight(in: options, selection: "missing") == 1)
        #expect(SeedSelectModel.boundaryIndex(in: options, last: false) == 1)
        #expect(SeedSelectModel.boundaryIndex(in: options, last: true) == 3)

        #expect(SeedSelectModel.stepIndex(in: options, from: 1, delta: 1) == 3)
        #expect(SeedSelectModel.stepIndex(in: options, from: 3, delta: 1) == 1)
        #expect(SeedSelectModel.stepIndex(in: options, from: 1, delta: -1) == 3)
        #expect(SeedSelectModel.stepIndex(in: options, from: nil, delta: 1) == 1)
        #expect(SeedSelectModel.stepIndex(in: options, from: nil, delta: -1) == 3)

        #expect(SeedSelectModel.typeAheadIndex(in: options, prefix: "a", after: nil) == nil) // Alpha is disabled
        #expect(SeedSelectModel.typeAheadIndex(in: options, prefix: "de", after: 1) == 3)
        #expect(SeedSelectModel.typeAheadIndex(in: options, prefix: "b", after: 3) == 1)

        let allDisabled = [SeedSelectOption("x", title: "X", isDisabled: true)]
        #expect(SeedSelectModel.initialHighlight(in: allDisabled, selection: "x") == nil)
        #expect(SeedSelectModel.stepIndex(in: allDisabled, from: nil, delta: 1) == nil)
    }

    @Test func placementOpensBelowFlipsAboveClampsAndSupportsNegativeDisplays() {
        let screen = NSRect(x: 0, y: 0, width: 1440, height: 900)

        // Plenty of room below -> opens below, leading aligned
        let midAnchor = NSRect(x: 500, y: 500, width: 240, height: 32)
        let below = SeedDropdownPlacement.frame(anchor: midAnchor, preferredSize: NSSize(width: 260, height: 200), visibleScreen: screen)
        #expect(!below.opensAbove)
        #expect(below.frame.minX == 500)
        #expect(below.frame.maxY == midAnchor.minY - 4)
        #expect(below.frame.width == 260 && below.frame.height == 200)

        // Near bottom -> flips above anchor
        let bottomAnchor = NSRect(x: 500, y: 80, width: 240, height: 32)
        let above = SeedDropdownPlacement.frame(anchor: bottomAnchor, preferredSize: NSSize(width: 240, height: 220), visibleScreen: screen)
        #expect(above.opensAbove)
        #expect(above.frame.minY == bottomAnchor.maxY + 4)
        #expect(above.frame.height == 220)

        // Leading panel wider than trigger right-aligns to stay inside parent window margin.
        let parent = NSRect(x: 200, y: 200, width: 862, height: 622)
        let rightEdgeTrigger = NSRect(x: 840, y: 480, width: 196, height: 32)
        let aligned = SeedDropdownPlacement.frame(
            anchor: rightEdgeTrigger,
            preferredSize: NSSize(width: 220, height: 180),
            visibleScreen: screen,
            parentFrame: parent,
            alignment: .leading
        )
        #expect(aligned.frame.maxX == rightEdgeTrigger.maxX)

        // Custom vertical gap (e.g. compact floating pill) clears below the trigger cleanly.
        let pillAnchor = NSRect(x: 600, y: 830, width: 36, height: 28)
        let pillMenu = SeedDropdownPlacement.frame(
            anchor: pillAnchor,
            preferredSize: NSSize(width: 256, height: 320),
            visibleScreen: screen,
            alignment: .trailing,
            gap: 21
        )
        #expect(!pillMenu.opensAbove)
        #expect(pillMenu.frame.maxY == pillAnchor.minY - 21)
        #expect(pillMenu.frame.maxX == pillAnchor.maxX)

        // Trailing alignment near right edge clamps cleanly inside screen margin
        let rightAnchor = NSRect(x: 1380, y: 700, width: 48, height: 28)
        let trailing = SeedDropdownPlacement.frame(
            anchor: rightAnchor,
            preferredSize: NSSize(width: 260, height: 180),
            visibleScreen: screen,
            alignment: .trailing
        )
        #expect(trailing.frame.maxX <= screen.maxX - 8)
        #expect(trailing.frame.minX >= screen.minX + 8)

        // Secondary monitor with negative origin
        let leftScreen = NSRect(x: -1440, y: 25, width: 1440, height: 875)
        let leftAnchor = NSRect(x: -1430, y: 600, width: 220, height: 32)
        let onLeft = SeedDropdownPlacement.frame(anchor: leftAnchor, preferredSize: NSSize(width: 240, height: 150), visibleScreen: leftScreen)
        #expect(onLeft.frame.minX >= leftScreen.minX + 8)
        #expect(!onLeft.opensAbove)

        // Resizing keeps top anchored when opened below, bottom anchored when opened above,
        // and never grows past the screen edge onto the trigger.
        let shrunkBelow = SeedDropdownPlacement.resizedFrame(current: below.frame, opensAbove: false, newHeight: 96, visibleScreen: screen)
        #expect(shrunkBelow.maxY == below.frame.maxY && shrunkBelow.height == 96)
        let grownPastBottom = SeedDropdownPlacement.resizedFrame(
            current: NSRect(x: 500, y: 120, width: 240, height: 80),
            opensAbove: false,
            newHeight: 264,
            visibleScreen: screen
        )
        #expect(grownPastBottom.maxY == 200 && grownPastBottom.minY >= screen.minY + 8)
        let shrunkAbove = SeedDropdownPlacement.resizedFrame(current: above.frame, opensAbove: true, newHeight: 96, visibleScreen: screen)
        #expect(shrunkAbove.minY == above.frame.minY && shrunkAbove.height == 96)
    }

    @MainActor
    @Test func coordinatorInheritsParentAppearanceAndSharingTypeAndClosesPreviousPanel() {
        _ = NSApplication.shared
        let coordinator = SeedDropdownCoordinator.shared
        coordinator.close()
        defer { coordinator.close() }

        let parent = NSWindow(
            contentRect: NSRect(x: -18_000, y: -18_000, width: 420, height: 320),
            styleMask: [.titled],
            backing: .buffered,
            defer: false
        )
        parent.isReleasedWhenClosed = false
        parent.appearance = NSAppearance(named: .darkAqua)
        parent.sharingType = .none
        let anchor = NSView(frame: NSRect(x: 40, y: 200, width: 220, height: 32))
        parent.contentView?.addSubview(anchor)
        defer { parent.orderOut(nil); parent.close() }

        let firstID = UUID()
        var firstClosed = 0
        coordinator.present(
            id: firstID,
            from: anchor,
            preferredSize: NSSize(width: 240, height: 120),
            content: Text("First"),
            onKeyDown: { _ in false },
            onClose: { firstClosed += 1 }
        )

        #expect(coordinator.isOpen(for: firstID))
        #expect(coordinator.activePanel?.sharingType == NSWindow.SharingType.none)
        #expect(coordinator.activePanel?.appearance?.name == .darkAqua)
        #expect(coordinator.activePanel?.contentView?.acceptsFirstMouse(for: nil) == true)
        #expect(parent.childWindows?.contains(where: { $0 === coordinator.activePanel }) == true)

        // Explicit SwiftUI colorScheme overrides parent NSWindow appearance (e.g. dark pill in light mode).
        parent.appearance = NSAppearance(named: .aqua)
        let darkOverrideID = UUID()
        coordinator.present(
            id: darkOverrideID,
            from: anchor,
            preferredSize: NSSize(width: 240, height: 120),
            colorScheme: .dark,
            content: Text("DarkOverride"),
            onKeyDown: { _ in false },
            onClose: {}
        )
        #expect(coordinator.activePanel?.appearance?.name == .darkAqua)
        coordinator.close()

        // Background anchor view never intercepts pointer hit-testing.
        let passThrough = SeedDropdownAnchorView(frame: NSRect(x: 0, y: 0, width: 120, height: 32))
        #expect(passThrough.hitTest(NSPoint(x: 60, y: 16)) == nil)

        // Opening a second dropdown replaces the first cleanly.
        let secondID = UUID()
        var secondClosed = 0
        coordinator.present(
            id: secondID,
            from: anchor,
            preferredSize: NSSize(width: 240, height: 120),
            content: Text("Second"),
            onKeyDown: { _ in false },
            onClose: { secondClosed += 1 }
        )
        #expect(firstClosed == 1)
        #expect(!coordinator.isOpen(for: firstID) && coordinator.isOpen(for: secondID))

        // Toggling the same owner closes instead of duplicating.
        coordinator.present(
            id: secondID,
            from: anchor,
            preferredSize: NSSize(width: 240, height: 120),
            content: Text("Second"),
            onKeyDown: { _ in false },
            onClose: { secondClosed += 1 }
        )
        #expect(secondClosed == 1)
        #expect(!coordinator.isOpen)
    }

    @MainActor
    @Test func dropdownColorsMeetAAContrastInLightAndDark() {
        let ink = SetupTheme.Pair(P.ink)
        let ink2 = SetupTheme.Pair(P.ink2)
        let accent = SetupTheme.Pair(P.accent)
        let surface = SetupTheme.Pair(P.surface)
        let quiet = SetupTheme.Pair(P.quiet)
        let tint = SetupTheme.Pair(P.tint)

        for (name, fg, bg) in [
            ("option ink on surface", ink, surface),
            ("option ink on hover quiet", ink, quiet),
            ("selected accent on tint", accent, tint),
            ("placeholder ink2 on surface", ink2, surface),
        ] {
            #expect(SetupTheme.contrast(fg.light, bg.light) >= 4.5, "\(name) light contrast too low")
            #expect(SetupTheme.contrast(fg.dark, bg.dark) >= 4.5, "\(name) dark contrast too low")
        }
    }

    @MainActor
    @Test func selectPanelKeyboardFlowFiltersEscapesAndCommitsSelection() throws {
        var chosen: String?
        var closed = 0
        var layoutChanges: [Bool] = []
        let apps = (1...12).map { SeedSelectOption("app-\($0)", title: $0 == 7 ? "微信" : "App \($0)") }
        let state = SeedSelectPanelState(
            options: apps,
            selection: "app-1",
            searchable: nil,
            emptyText: "无",
            onSelect: { chosen = $0 }
        )
        state.onLayoutChange = { layoutChanges.append($0) }
        #expect(state.isSearchable)
        #expect(state.highlightedIndex == 0)

        func key(_ code: UInt16, chars: String = "") throws -> NSEvent {
            try #require(NSEvent.keyEvent(
                with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
                windowNumber: 0, context: nil, characters: chars, charactersIgnoringModifiers: chars,
                isARepeat: false, keyCode: code
            ))
        }

        // Filter narrows to 1 item; first Esc clears filter instead of closing.
        state.query = "微信"
        #expect(state.filtered.map(\.value) == ["app-7"])
        #expect(state.highlightedIndex == 0)
        #expect(layoutChanges.last == false)

        #expect(state.handleKeyDown(try key(53)) { closed += 1 })
        #expect(state.query.isEmpty && closed == 0)

        // Arrow down moves highlight from index 0 to index 1, Return commits app-2.
        #expect(state.handleKeyDown(try key(125)) { closed += 1 })
        #expect(state.highlightedIndex == 1)
        #expect(state.handleKeyDown(try key(36)) { closed += 1 })
        #expect(chosen == "app-2" && closed == 1)

        // Second Esc when query is empty closes.
        #expect(state.handleKeyDown(try key(53)) { closed += 1 })
        #expect(closed == 2)
    }

    @MainActor
    @Test func menuPanelKeyboardSkipsDisabledAndRunsAction() throws {
        var fired: [String] = []
        var closed = 0
        let sections = [
            SeedMenuSection([
                SeedMenuItem(title: "禁用项", isDisabled: true) { fired.append("disabled") },
                SeedMenuItem(title: "后台", isSelected: true) { fired.append("background") },
            ]),
            SeedMenuSection([
                SeedMenuItem(title: "设置…") { fired.append("settings") },
            ]),
        ]
        let menu = SeedMenuPanelState(sections: sections)
        func key(_ code: UInt16) throws -> NSEvent {
            try #require(NSEvent.keyEvent(
                with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
                windowNumber: 0, context: nil, characters: "", charactersIgnoringModifiers: "",
                isARepeat: false, keyCode: code
            ))
        }

        // First Down skips disabled index 0 and lands on index 1 ("后台").
        #expect(menu.handleKeyDown(try key(125)) { closed += 1 })
        #expect(menu.highlightedFlatIndex == 1)
        // Second Down lands on index 2 ("设置…"), Return closes and invokes action.
        #expect(menu.handleKeyDown(try key(125)) { closed += 1 })
        #expect(menu.highlightedFlatIndex == 2)
        #expect(menu.handleKeyDown(try key(36)) { closed += 1 })
        #expect(closed == 1 && fired == ["settings"])
    }

    @MainActor
    private static func pump(_ seconds: TimeInterval = 0.06) {
        RunLoop.current.run(until: Date().addingTimeInterval(seconds))
    }

    @MainActor
    private static func firstAnchor(in root: NSView) -> SeedDropdownAnchorView? {
        if let anchor = root as? SeedDropdownAnchorView { return anchor }
        for child in root.subviews {
            if let hit = firstAnchor(in: child) { return hit }
        }
        return nil
    }

    @MainActor
    private static func sendClick(in window: NSWindow, at point: NSPoint) {
        let now = ProcessInfo.processInfo.systemUptime
        if let down = NSEvent.mouseEvent(
            with: .leftMouseDown, location: point, modifierFlags: [], timestamp: now,
            windowNumber: window.windowNumber, context: nil, eventNumber: 1, clickCount: 1, pressure: 1
        ) {
            window.sendEvent(down)
        }
        if let up = NSEvent.mouseEvent(
            with: .leftMouseUp, location: point, modifierFlags: [], timestamp: now + 0.02,
            windowNumber: window.windowNumber, context: nil, eventNumber: 2, clickCount: 1, pressure: 0
        ) {
            window.sendEvent(up)
        }
        pump(0.10)
    }

    @MainActor
    @Test func selectInsideSettingsStylesOpensAndCommitsRunningApp() throws {
        _ = NSApplication.shared
        let coordinator = SeedDropdownCoordinator.shared
        coordinator.close()
        defer { coordinator.close() }

        let apps = ["备忘录", "访达", "Safari"]
        var selection = ""
        let binding = Binding(get: { selection }, set: { selection = $0 })
        let view = SeedSelect(
            "应用",
            selection: binding,
            options: apps.map { SeedSelectOption($0, title: $0) },
            placeholder: "选择正在运行的应用"
        )
        .frame(width: 240)
        .padding(16)
        .buttonStyle(SeedSecondaryButton())
        .toggleStyle(SeedSwitch())

        let host = NSHostingView(rootView: view)
        host.frame = NSRect(x: 0, y: 0, width: 280, height: 80)
        let window = NSWindow(
            contentRect: NSRect(x: -18_000, y: -18_000, width: 280, height: 80),
            styleMask: [.titled],
            backing: .buffered,
            defer: false
        )
        window.isReleasedWhenClosed = false
        window.contentView = host
        window.orderFront(nil)
        defer { window.orderOut(nil); window.close() }

        Self.pump(0.15)
        let anchor = try #require(Self.firstAnchor(in: host))
        let triggerRect = anchor.convert(anchor.bounds, to: nil)
        Self.sendClick(in: window, at: NSPoint(x: triggerRect.midX, y: triggerRect.midY))

        let panel = try #require(coordinator.activePanel)
        // Row 1 ("访达"): top padding (4) + row 0 (30) + spacing (2) + half of row 1 (15) = 51pt from top.
        Self.sendClick(in: panel, at: NSPoint(x: panel.frame.width / 2, y: panel.frame.height - 51))
        #expect(!coordinator.isOpen)
        #expect(selection == "访达")
    }

    @MainActor
    @Test func islandPanelMoreMenuOpensAndCommitsOnFirstClick() throws {
        _ = NSApplication.shared
        let coordinator = SeedDropdownCoordinator.shared
        coordinator.close()
        defer { coordinator.close() }

        let state = onboardingState()
        state.mode = .background

        let session = IslandSession(state: state, preview: .ready)
        let panel = IslandPanel(session: session)
        panel.appearance = NSAppearance(named: .aqua)
        panel.setContentSize(session.size)
        panel.setFrameOrigin(NSPoint(x: -18_000, y: -18_000))
        panel.orderFront(nil)
        defer { panel.orderOut(nil); panel.close() }

        Self.pump(0.15)
        #expect(panel.contentView?.acceptsFirstMouse(for: nil) == true)

        let content = try #require(panel.contentView)
        let anchor = try #require(Self.firstAnchor(in: content))
        let triggerRect = anchor.convert(anchor.bounds, to: nil)
        Self.sendClick(in: panel, at: NSPoint(x: triggerRect.midX, y: triggerRect.midY))

        let menuPanel = try #require(coordinator.activePanel)
        #expect(menuPanel.appearance?.name == .darkAqua)
        #expect(menuPanel.contentView?.acceptsFirstMouse(for: nil) == true)

        // Click the top row ("预演" / Dry run) inside the non-activating menu panel.
        Self.sendClick(in: menuPanel, at: NSPoint(x: menuPanel.frame.width / 2, y: menuPanel.frame.height - 24))
        #expect(!coordinator.isOpen)
        #expect(state.mode == .dryRun)
    }
}
