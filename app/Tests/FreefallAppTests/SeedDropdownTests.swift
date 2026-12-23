import AppKit
import FreefallClient
import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@Suite(.serialized) struct SeedDropdownTests {
    @Test func displayResolvesSelectionFallbackAndPlaceholder() {
        let prompt = "选择正在运行的应用"
        let options = [
            SeedSelectOption("", title: prompt),
            SeedSelectOption("ark", title: "火山方舟"),
            SeedSelectOption("key", title: "OPENAI_API_KEY", monospaced: true),
            SeedSelectOption("local", title: "SenseVoice Small", detail: "本机转写"),
        ]

        let matched = SeedSelectModel.resolveDisplay(options: options, selection: "local", placeholder: prompt)
        #expect(matched == SeedSelectDisplay(text: "SenseVoice Small", isPlaceholder: false, isMonospaced: false))

        let mono = SeedSelectModel.resolveDisplay(options: options, selection: "key", placeholder: prompt)
        #expect(mono == SeedSelectDisplay(text: "OPENAI_API_KEY", isPlaceholder: false, isMonospaced: true))

        // Selectable empty option displays muted placeholder styling when chosen.
        let cleared = SeedSelectModel.resolveDisplay(options: options, selection: "", placeholder: prompt)
        #expect(cleared == SeedSelectDisplay(text: prompt, isPlaceholder: true, isMonospaced: false))

        // When a previously selected app exits and leaves options, fallback keeps UI honest.
        let exited = SeedSelectModel.resolveDisplay(options: options, selection: "Slack", placeholder: prompt, fallback: "Slack")
        #expect(exited == SeedSelectDisplay(text: "Slack", isPlaceholder: false, isMonospaced: false))

        let emptyList = SeedSelectModel.resolveDisplay(options: [SeedSelectOption<String>](), selection: "", placeholder: prompt)
        #expect(emptyList == SeedSelectDisplay(text: prompt, isPlaceholder: true, isMonospaced: false))
    }

    @Test func filterMatchesTitleAndDetailCaseInsensitively() {
        let options = [
            SeedSelectOption("notes", title: "备忘录"),
            SeedSelectOption("wechat", title: "微信"),
            SeedSelectOption("safari", title: "Safari 浏览器"),
            SeedSelectOption("sv", title: "SenseVoice Small", detail: "本机转写"),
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

        // Leading panel wider than trigger right-aligns to stay inside parent window margin,
        // both on initial placement and when dynamically widened after refresh.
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
        let widenedX = SeedDropdownPlacement.alignedX(
            anchor: rightEdgeTrigger,
            width: 280,
            visibleScreen: screen,
            parentFrame: parent,
            alignment: .leading
        )
        #expect(widenedX + 280 == rightEdgeTrigger.maxX)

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
        // Dynamically widening a right-edge leading panel re-aligns flush inside parentFrame.
        let rightAnchor = NSView(frame: NSRect(x: 200, y: 200, width: 200, height: 32))
        parent.contentView?.addSubview(rightAnchor)
        let resizeID = UUID()
        coordinator.present(
            id: resizeID,
            from: rightAnchor,
            preferredSize: NSSize(width: 200, height: 120),
            content: Text("Resize"),
            onKeyDown: { _ in false },
            onClose: {}
        )
        coordinator.resize(height: 120, width: 260)
        if let panelFrame = coordinator.activePanel?.frame {
            #expect(panelFrame.maxX <= parent.frame.maxX)
        }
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
        let savedVariant = Theme.variant
        defer { Theme.variant = savedVariant }
        for variant in Theme.Variant.allCases {
            Theme.variant = variant
            let ink = SetupTheme.Pair(P.ink)
            let ink2 = SetupTheme.Pair(P.ink2)
            let accent = SetupTheme.Pair(P.accent)
            let surface = SetupTheme.Pair(P.surface)
            let elevated = SetupTheme.Pair(P.elevated)
            let quiet = SetupTheme.Pair(P.quiet)
            let tint = SetupTheme.Pair(P.tint)

            for (name, fg, bg) in [
                ("option ink on surface", ink, surface),
                ("option ink on elevated", ink, elevated),
                ("option ink on hover quiet", ink, quiet),
                ("selected accent on tint", accent, tint),
                ("placeholder ink2 on surface", ink2, surface),
                ("placeholder ink2 on elevated", ink2, elevated),
            ] {
                #expect(SetupTheme.contrast(fg.light, bg.light) >= 4.5, "\(variant.rawValue) \(name) light contrast too low")
                #expect(SetupTheme.contrast(fg.dark, bg.dark) >= 4.5, "\(variant.rawValue) \(name) dark contrast too low")
            }
        }
    }

    private static func keyEvent(
        _ code: UInt16,
        chars: String = "",
        modifiers: NSEvent.ModifierFlags = []
    ) throws -> NSEvent {
        try #require(NSEvent.keyEvent(
            with: .keyDown, location: .zero, modifierFlags: modifiers, timestamp: 0,
            windowNumber: 0, context: nil, characters: chars, charactersIgnoringModifiers: chars,
            isARepeat: false, keyCode: code
        ))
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

        // System shortcuts (Command/Control/Option) pass through untouched.
        #expect(!state.handleKeyDown(try Self.keyEvent(36, modifiers: .command)) { closed += 1 })
        #expect(!state.handleKeyDown(try Self.keyEvent(125, modifiers: .control)) { closed += 1 })
        #expect(chosen == nil && closed == 0 && state.highlightedIndex == 0)

        // Filter narrows to 1 item; first Esc clears filter instead of closing.
        state.query = "微信"
        #expect(state.filtered.map(\.value) == ["app-7"])
        #expect(state.highlightedIndex == 0)
        #expect(layoutChanges.last == false)

        #expect(state.handleKeyDown(try Self.keyEvent(53)) { closed += 1 })
        #expect(state.query.isEmpty && closed == 0)

        // Arrow down moves highlight from index 0 to index 1, Return commits app-2.
        #expect(state.handleKeyDown(try Self.keyEvent(125)) { closed += 1 })
        #expect(state.highlightedIndex == 1)
        #expect(state.handleKeyDown(try Self.keyEvent(36)) { closed += 1 })
        #expect(chosen == "app-2" && closed == 1)

        // Second Esc when query is empty closes and consumes the key.
        #expect(state.handleKeyDown(try Self.keyEvent(53)) { closed += 1 })
        #expect(closed == 2)

        // Tab closes the dropdown without swallowing focus traversal.
        #expect(!state.handleKeyDown(try Self.keyEvent(48)) { closed += 1 })
        #expect(closed == 3)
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

        // System shortcuts pass through untouched.
        #expect(!menu.handleKeyDown(try Self.keyEvent(36, modifiers: .command)) { closed += 1 })
        #expect(fired.isEmpty && closed == 0)

        // First Down skips disabled index 0 and lands on index 1 ("后台").
        #expect(menu.handleKeyDown(try Self.keyEvent(125)) { closed += 1 })
        #expect(menu.highlightedFlatIndex == 1)
        // Second Down lands on index 2 ("设置…"), Return closes and invokes action.
        #expect(menu.handleKeyDown(try Self.keyEvent(125)) { closed += 1 })
        #expect(menu.highlightedFlatIndex == 2)
        #expect(menu.handleKeyDown(try Self.keyEvent(36)) { closed += 1 })
        #expect(closed == 1 && fired == ["settings"])

        // Tab closes menu while letting focus move in reading order.
        #expect(!menu.handleKeyDown(try Self.keyEvent(48)) { closed += 1 })
        #expect(closed == 2)
    }

    @MainActor
    private static func waitUntil(timeout: TimeInterval = 2.0, _ condition: () -> Bool) -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while !condition() && Date() < deadline {
            RunLoop.current.run(until: Date().addingTimeInterval(0.01))
        }
        return condition()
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
    }

    @MainActor
    @Test func selectInsideSettingsStylesOpensCommitsAndClearsRunningApp() throws {
        _ = NSApplication.shared
        let coordinator = SeedDropdownCoordinator.shared
        coordinator.close()
        defer { coordinator.close() }

        let prompt = "选择正在运行的应用"
        let apps = ["备忘录", "访达", "Safari"]
        var selection = ""
        let binding = Binding(get: { selection }, set: { selection = $0 })
        let view = SeedSelect(
            "应用",
            selection: binding,
            options: SettingsView.appSelectOptions(apps: apps, emptyTitle: prompt, selection: selection),
            placeholder: prompt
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

        #expect(Self.waitUntil {
            window.layoutIfNeeded()
            guard let anchor = Self.firstAnchor(in: host) else { return false }
            let rect = anchor.convert(anchor.bounds, to: nil)
            return rect.width >= 200 && rect.minX > 0 && rect.minY > 0
        })
        let anchor = try #require(Self.firstAnchor(in: host))
        let triggerRect = anchor.convert(anchor.bounds, to: nil)
        Self.sendClick(in: window, at: NSPoint(x: triggerRect.midX, y: triggerRect.midY))

        #expect(Self.waitUntil {
            guard let active = coordinator.activePanel, let root = active.contentView else { return false }
            active.layoutIfNeeded()
            return !root.subviews.isEmpty
        })
        let panel = try #require(coordinator.activePanel)
        // Row 0 is the clear option ("选择正在运行的应用"); row 2 is "访达":
        // top padding (4) + 2 * (row 30 + spacing 2) + half row (15) = 83pt from top.
        Self.sendClick(in: panel, at: NSPoint(x: panel.frame.width / 2, y: panel.frame.height - 83))
        #expect(Self.waitUntil { !coordinator.isOpen && selection == "访达" })

        // Reopen and pick row 0 to clear selection back to empty.
        Self.sendClick(in: window, at: NSPoint(x: triggerRect.midX, y: triggerRect.midY))
        #expect(Self.waitUntil {
            guard let active = coordinator.activePanel, let root = active.contentView else { return false }
            active.layoutIfNeeded()
            return !root.subviews.isEmpty
        })
        let panel2 = try #require(coordinator.activePanel)
        Self.sendClick(in: panel2, at: NSPoint(x: panel2.frame.width / 2, y: panel2.frame.height - 19))
        #expect(Self.waitUntil { !coordinator.isOpen && selection.isEmpty })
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

        let content = try #require(panel.contentView)
        #expect(content.acceptsFirstMouse(for: nil) == true)
        #expect(Self.waitUntil {
            panel.layoutIfNeeded()
            guard let anchor = Self.firstAnchor(in: content) else { return false }
            let rect = anchor.convert(anchor.bounds, to: nil)
            return rect.width > 0 && rect.minX > 0 && rect.minY > 0
        })

        let anchor = try #require(Self.firstAnchor(in: content))
        let triggerRect = anchor.convert(anchor.bounds, to: nil)
        Self.sendClick(in: panel, at: NSPoint(x: triggerRect.midX, y: triggerRect.midY))

        #expect(Self.waitUntil {
            guard let active = coordinator.activePanel, let root = active.contentView else { return false }
            active.layoutIfNeeded()
            return !root.subviews.isEmpty
        })
        let menuPanel = try #require(coordinator.activePanel)
        #expect(menuPanel.appearance?.name == .darkAqua)
        #expect(menuPanel.styleMask.contains(.nonactivatingPanel))
        #expect(menuPanel.canBecomeKey)
        #expect(menuPanel.contentView?.acceptsFirstMouse(for: nil) == true)

        // StarDive's own injected events must be ignored by both the panel and coordinator monitors.
        let topRowPoint = NSPoint(x: menuPanel.frame.width / 2, y: menuPanel.frame.height - 24)
        let screenPoint = menuPanel.convertPoint(toScreen: topRowPoint)
        if let cgDown = CGEvent(mouseEventSource: nil, mouseType: .leftMouseDown, mouseCursorPosition: screenPoint, mouseButton: .left),
           let cgUp = CGEvent(mouseEventSource: nil, mouseType: .leftMouseUp, mouseCursorPosition: screenPoint, mouseButton: .left) {
            cgDown.setIntegerValueField(.eventSourceUserData, value: StarDive.eventTag)
            cgUp.setIntegerValueField(.eventSourceUserData, value: StarDive.eventTag)
            if let nsDown = NSEvent(cgEvent: cgDown), let nsUp = NSEvent(cgEvent: cgUp) {
                #expect(InjectedInput.isOurs(nsDown.cgEvent))
                menuPanel.sendEvent(nsDown)
                menuPanel.sendEvent(nsUp)
            }
        }
        if let cgEsc = CGEvent(keyboardEventSource: nil, virtualKey: 53, keyDown: true) {
            cgEsc.setIntegerValueField(.eventSourceUserData, value: StarDive.eventTag)
            if let nsEsc = NSEvent(cgEvent: cgEsc) {
                #expect(InjectedInput.isOurs(nsEsc.cgEvent))
                NSApplication.shared.postEvent(nsEsc, atStart: true)
                if let dequeued = NSApplication.shared.nextEvent(
                    matching: .keyDown,
                    until: Date(timeIntervalSinceNow: 0.1),
                    inMode: .default,
                    dequeue: true
                ) {
                    NSApplication.shared.sendEvent(dequeued)
                }
            }
        }
        if let cgScroll = CGEvent(scrollWheelEvent2Source: nil, units: .line, wheelCount: 1, wheel1: -5, wheel2: 0, wheel3: 0) {
            cgScroll.setIntegerValueField(.eventSourceUserData, value: StarDive.eventTag)
            if let nsScroll = NSEvent(cgEvent: cgScroll) {
                #expect(InjectedInput.isOurs(nsScroll.cgEvent))
                menuPanel.sendEvent(nsScroll)
            }
        }
        #expect(coordinator.isOpen)
        #expect(state.mode == .background)

        // A real user click on the top row ("预演" / Dry run) commits and closes.
        Self.sendClick(in: menuPanel, at: topRowPoint)
        #expect(Self.waitUntil { !coordinator.isOpen && state.mode == .dryRun })
    }
}
