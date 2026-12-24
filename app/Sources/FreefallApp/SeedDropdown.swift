import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

// MARK: - Data Models

struct SeedSelectOption<Value: Hashable>: Equatable {
    let value: Value
    let title: String
    var detail: String? = nil
    var monospaced: Bool = false
    var isDisabled: Bool = false

    init(_ value: Value, title: String, detail: String? = nil,
         monospaced: Bool = false, isDisabled: Bool = false) {
        self.value = value
        self.title = title
        self.detail = detail
        self.monospaced = monospaced
        self.isDisabled = isDisabled
    }
}

struct SeedSelectDisplay: Equatable {
    let text: String
    let isPlaceholder: Bool
    let isMonospaced: Bool
}

enum SeedDropdownNavigation {
    static func stepIndex(count: Int, isDisabled: (Int) -> Bool, from current: Int?, delta: Int) -> Int? {
        guard count > 0, delta != 0 else { return nil }
        let step = delta > 0 ? 1 : -1
        let start = current ?? (step > 0 ? -1 : count)
        for offset in 1...count {
            let candidate = ((start + step * offset) % count + count) % count
            if !isDisabled(candidate) { return candidate }
        }
        return nil
    }

    static func hasSystemModifier(_ event: NSEvent) -> Bool {
        !event.modifierFlags.intersection([.command, .control, .option]).isEmpty
    }
}

enum SeedSelectModel {
    static let defaultSearchThreshold = 12

    static func resolveDisplay<V: Hashable>(
        options: [SeedSelectOption<V>],
        selection: V,
        placeholder: String,
        fallback: String? = nil
    ) -> SeedSelectDisplay {
        if let matched = options.first(where: { $0.value == selection }) {
            let actsAsPlaceholder = !placeholder.isEmpty && matched.title == placeholder
            return SeedSelectDisplay(
                text: matched.title,
                isPlaceholder: actsAsPlaceholder,
                isMonospaced: matched.monospaced
            )
        }
        if let fallback, !fallback.isEmpty {
            return SeedSelectDisplay(text: fallback, isPlaceholder: false, isMonospaced: false)
        }
        return SeedSelectDisplay(text: placeholder, isPlaceholder: true, isMonospaced: false)
    }

    static func filter<V: Hashable>(_ options: [SeedSelectOption<V>], query: String) -> [SeedSelectOption<V>] {
        let trimmed = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return options }
        return options.filter { option in
            option.title.localizedCaseInsensitiveContains(trimmed)
                || (option.detail?.localizedCaseInsensitiveContains(trimmed) ?? false)
        }
    }

    static func initialHighlight<V: Hashable>(in options: [SeedSelectOption<V>], selection: V) -> Int? {
        if let selected = options.firstIndex(where: { $0.value == selection && !$0.isDisabled }) {
            return selected
        }
        return options.firstIndex { !$0.isDisabled }
    }

    static func stepIndex<V: Hashable>(in options: [SeedSelectOption<V>], from current: Int?, delta: Int) -> Int? {
        SeedDropdownNavigation.stepIndex(
            count: options.count,
            isDisabled: { options[$0].isDisabled },
            from: current,
            delta: delta
        )
    }

    static func boundaryIndex<V: Hashable>(in options: [SeedSelectOption<V>], last: Bool) -> Int? {
        last ? options.lastIndex { !$0.isDisabled } : options.firstIndex { !$0.isDisabled }
    }

    static func typeAheadIndex<V: Hashable>(
        in options: [SeedSelectOption<V>],
        prefix: String,
        after current: Int?
    ) -> Int? {
        let needle = prefix.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !needle.isEmpty, !options.isEmpty else { return nil }
        let count = options.count
        let start = current.map { ($0 + 1) % count } ?? 0
        for offset in 0..<count {
            let idx = (start + offset) % count
            let option = options[idx]
            guard !option.isDisabled else { continue }
            if option.title.range(of: needle, options: [.caseInsensitive, .anchored]) != nil {
                return idx
            }
        }
        return nil
    }
}

struct SeedMenuItem: Identifiable {
    let id: String
    let title: String
    var detail: String? = nil
    var symbol: String? = nil
    var isSelected: Bool = false
    var isDisabled: Bool = false
    var isDestructive: Bool = false
    let action: () -> Void

    init(id: String? = nil, title: String, detail: String? = nil, symbol: String? = nil,
         isSelected: Bool = false, isDisabled: Bool = false, isDestructive: Bool = false,
         action: @escaping () -> Void) {
        self.id = id ?? title
        self.title = title
        self.detail = detail
        self.symbol = symbol
        self.isSelected = isSelected
        self.isDisabled = isDisabled
        self.isDestructive = isDestructive
        self.action = action
    }
}

struct SeedMenuSection {
    let items: [SeedMenuItem]
    init(_ items: [SeedMenuItem]) { self.items = items }
}

// MARK: - Placement Geometry

enum SeedDropdownPlacement {
    enum HorizontalAlignment {
        case leading
        case trailing
    }

    struct Result: Equatable {
        let frame: NSRect
        let opensAbove: Bool
    }

    static func alignedX(
        anchor: NSRect,
        width: CGFloat,
        visibleScreen: NSRect,
        parentFrame: NSRect? = nil,
        alignment: HorizontalAlignment = .leading,
        margin: CGFloat = 8
    ) -> CGFloat {
        var desiredX = alignment == .trailing ? anchor.maxX - width : anchor.minX
        if alignment == .leading, let parentFrame,
           desiredX + width > parentFrame.maxX - margin,
           anchor.maxX - width >= parentFrame.minX + margin {
            desiredX = anchor.maxX - width
        }
        let minX = visibleScreen.minX + margin
        let maxX = max(minX, visibleScreen.maxX - margin - width)
        return min(max(desiredX, minX), maxX).rounded()
    }

    static func frame(
        anchor: NSRect,
        preferredSize: NSSize,
        visibleScreen: NSRect,
        parentFrame: NSRect? = nil,
        alignment: HorizontalAlignment = .leading,
        gap: CGFloat = 4,
        margin: CGFloat = 8
    ) -> Result {
        let maxWidth = max(120, visibleScreen.width - margin * 2)
        let width = min(maxWidth, max(preferredSize.width, anchor.width))
        let x = alignedX(
            anchor: anchor,
            width: width,
            visibleScreen: visibleScreen,
            parentFrame: parentFrame,
            alignment: alignment,
            margin: margin
        )

        let spaceBelow = max(0, anchor.minY - gap - (visibleScreen.minY + margin))
        let spaceAbove = max(0, (visibleScreen.maxY - margin) - (anchor.maxY + gap))
        let opensAbove = preferredSize.height > spaceBelow && spaceAbove > spaceBelow

        let availableHeight = max(44, opensAbove ? spaceAbove : spaceBelow)
        let height = min(preferredSize.height, availableHeight).rounded()
        let rawY = opensAbove ? (anchor.maxY + gap) : (anchor.minY - gap - height)
        let minY = visibleScreen.minY + margin
        let maxY = max(minY, visibleScreen.maxY - margin - height)
        let y = min(max(rawY, minY), maxY).rounded()

        return Result(frame: NSRect(x: x, y: y, width: width.rounded(), height: height), opensAbove: opensAbove)
    }

    static func resizedFrame(
        current: NSRect,
        opensAbove: Bool,
        newHeight: CGFloat,
        visibleScreen: NSRect,
        margin: CGFloat = 8
    ) -> NSRect {
        let availableHeight: CGFloat = opensAbove
            ? max(44, (visibleScreen.maxY - margin) - current.minY)
            : max(44, current.maxY - (visibleScreen.minY + margin))
        let clampedHeight = min(max(44, newHeight.rounded()), availableHeight)
        let y = opensAbove ? current.minY : (current.maxY - clampedHeight)
        return NSRect(x: current.minX, y: y.rounded(), width: current.width, height: clampedHeight)
    }
}

// MARK: - Floating Panel Coordinator

private final class SeedDropdownPanel: NSPanel {
    var allowsKeyFocus = false
    override var canBecomeKey: Bool { allowsKeyFocus }
    override var canBecomeMain: Bool { false }

    override func sendEvent(_ event: NSEvent) {
        switch event.type {
        case .keyDown, .keyUp, .flagsChanged, .scrollWheel,
             .leftMouseDown, .leftMouseUp, .leftMouseDragged,
             .rightMouseDown, .rightMouseUp, .rightMouseDragged,
             .otherMouseDown, .otherMouseUp, .otherMouseDragged:
            if InjectedInput.isOurs(event.cgEvent) { return }
        default: break
        }
        super.sendEvent(event)
    }
}

final class FirstMouseHostingView<Content: View>: NSHostingView<Content> {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
}

@MainActor
final class SeedDropdownCoordinator {
    static let shared = SeedDropdownCoordinator()

    private(set) var activePanel: NSPanel?
    private weak var parentWindow: NSWindow?
    private var parentWasKey = false
    private var anchorScreenRect: NSRect = .zero
    private var horizontalAlignment: SeedDropdownPlacement.HorizontalAlignment = .leading
    private var opensAbove = false
    private var visibleScreen: NSRect = .zero
    private var onClose: (() -> Void)?
    private var onKeyDown: ((NSEvent) -> Bool)?
    private var localMonitors: [Any] = []
    private var globalMonitors: [Any] = []
    private var observers: [NSObjectProtocol] = []
    private var ownerID: UUID?

    var isOpen: Bool { activePanel != nil }

    func isOpen(for id: UUID) -> Bool {
        ownerID == id && activePanel != nil
    }

    func present<Content: View>(
        id: UUID,
        from anchorView: NSView,
        preferredSize: NSSize,
        alignment: SeedDropdownPlacement.HorizontalAlignment = .leading,
        gap: CGFloat = 4,
        allowsKeyFocus: Bool = false,
        colorScheme: ColorScheme? = nil,
        content: Content,
        onKeyDown: @escaping (NSEvent) -> Bool,
        onClose: @escaping () -> Void
    ) {
        let wasSameOwner = isOpen(for: id)
        close()
        if wasSameOwner { return }
        guard let parent = anchorView.window else { return }

        let rectInWindow = anchorView.convert(anchorView.bounds, to: nil)
        let anchorRect = parent.convertToScreen(rectInWindow)
        let screen = parent.screen ?? NSScreen.screens.first { $0.frame.contains(anchorRect.origin) } ?? NSScreen.main
        let visible = screen?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let placement = SeedDropdownPlacement.frame(
            anchor: anchorRect,
            preferredSize: preferredSize,
            visibleScreen: visible,
            parentFrame: parent.frame,
            alignment: alignment,
            gap: gap
        )

        let panel = SeedDropdownPanel(
            contentRect: placement.frame,
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.allowsKeyFocus = allowsKeyFocus
        panel.becomesKeyOnlyIfNeeded = !allowsKeyFocus
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.isReleasedWhenClosed = false
        panel.hidesOnDeactivate = false
        panel.animationBehavior = .none
        panel.level = parent.level
        panel.sharingType = parent.sharingType
        panel.collectionBehavior = parent.collectionBehavior

        let isDark: Bool
        if let colorScheme {
            isDark = (colorScheme == .dark)
            panel.appearance = NSAppearance(named: isDark ? .darkAqua : .aqua)
        } else {
            let appearance = parent.effectiveAppearance
            isDark = appearance.bestMatch(from: [.darkAqua, .vibrantDark, .accessibilityHighContrastDarkAqua]) != nil
            panel.appearance = appearance
        }
        let root = content
            .environment(\.colorScheme, isDark ? .dark : .light)
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        let host = FirstMouseHostingView(rootView: root)
        host.sizingOptions = []
        host.autoresizingMask = [.width, .height]
        host.frame = NSRect(origin: .zero, size: placement.frame.size)
        host.wantsLayer = true
        host.layer?.cornerRadius = Theme.Radius.card
        host.layer?.masksToBounds = true
        panel.contentView = host

        self.activePanel = panel
        self.parentWindow = parent
        self.parentWasKey = parent.isKeyWindow
        self.anchorScreenRect = anchorRect
        self.horizontalAlignment = alignment
        self.opensAbove = placement.opensAbove
        self.visibleScreen = visible
        self.onClose = onClose
        self.onKeyDown = onKeyDown
        self.ownerID = id

        parent.addChildWindow(panel, ordered: .above)
        panel.setFrame(placement.frame, display: true)
        if allowsKeyFocus {
            panel.makeKeyAndOrderFront(nil)
        } else {
            panel.orderFront(nil)
        }

        installMonitors(parent: parent, panel: panel)
    }

    func resize(height: CGFloat, width: CGFloat? = nil, allowsKeyFocus: Bool? = nil) {
        guard let panel = activePanel else { return }
        if let allowsKeyFocus, let dropdown = panel as? SeedDropdownPanel, dropdown.allowsKeyFocus != allowsKeyFocus {
            dropdown.allowsKeyFocus = allowsKeyFocus
            dropdown.becomesKeyOnlyIfNeeded = !allowsKeyFocus
            if allowsKeyFocus { dropdown.makeKey() }
        }
        var current = panel.frame
        if let width {
            let maxWidth = max(120, visibleScreen.width - 16)
            let clampedWidth = min(maxWidth, max(anchorScreenRect.width, width)).rounded()
            if abs(clampedWidth - current.width) > 0.5 {
                current.origin.x = SeedDropdownPlacement.alignedX(
                    anchor: anchorScreenRect,
                    width: clampedWidth,
                    visibleScreen: visibleScreen,
                    parentFrame: parentWindow?.frame,
                    alignment: horizontalAlignment
                )
                current.size.width = clampedWidth
            }
        }
        let updated = SeedDropdownPlacement.resizedFrame(
            current: current,
            opensAbove: opensAbove,
            newHeight: height,
            visibleScreen: visibleScreen
        )
        if abs(updated.height - panel.frame.height) > 0.5
            || abs(updated.minY - panel.frame.minY) > 0.5
            || abs(updated.width - panel.frame.width) > 0.5
            || abs(updated.minX - panel.frame.minX) > 0.5 {
            panel.setFrame(updated, display: true)
        }
    }

    func close() {
        guard let panel = activePanel else { return }
        let restoreParent = (panel as? SeedDropdownPanel)?.allowsKeyFocus == true && parentWasKey ? parentWindow : nil
        let closeCallback = onClose

        for monitor in localMonitors { NSEvent.removeMonitor(monitor) }
        for monitor in globalMonitors { NSEvent.removeMonitor(monitor) }
        for observer in observers { NotificationCenter.default.removeObserver(observer) }
        localMonitors = []
        globalMonitors = []
        observers = []

        parentWindow?.removeChildWindow(panel)
        panel.orderOut(nil)

        activePanel = nil
        parentWindow = nil
        parentWasKey = false
        anchorScreenRect = .zero
        onClose = nil
        onKeyDown = nil
        ownerID = nil

        restoreParent?.makeKey()
        closeCallback?()

        // Keep panel and its NSHostingView alive until the active mouseUp/keyDown
        // event finishes unwinding, avoiding a use-after-free when closing from a row click.
        DispatchQueue.main.async {
            panel.contentView = nil
            withExtendedLifetime(panel) {}
        }
    }

    private func installMonitors(parent: NSWindow, panel: NSPanel) {
        let localMouse = NSEvent.addLocalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown, .otherMouseDown]) { [weak self] event in
            if InjectedInput.isOurs(event.cgEvent) { return event }
            guard let self, let active = self.activePanel else { return event }
            if event.window === active { return event }
            let screenPoint = NSEvent.mouseLocation
            if event.type == .leftMouseDown
                && self.anchorScreenRect.contains(screenPoint)
                && event.window === self.parentWindow {
                self.close()
                return nil
            }
            self.close()
            return event
        }
        if let localMouse { localMonitors.append(localMouse) }

        let localScroll = NSEvent.addLocalMonitorForEvents(matching: [.scrollWheel]) { [weak self] event in
            if InjectedInput.isOurs(event.cgEvent) { return event }
            guard let self, let active = self.activePanel else { return event }
            if active.frame.contains(NSEvent.mouseLocation) { return event }
            self.close()
            return event
        }
        if let localScroll { localMonitors.append(localScroll) }

        let localKey = NSEvent.addLocalMonitorForEvents(matching: [.keyDown]) { [weak self] event in
            if InjectedInput.isOurs(event.cgEvent) { return event }
            guard let self, let active = self.activePanel else { return event }
            if let client = active.firstResponder as? NSTextInputClient, client.hasMarkedText() {
                return event
            }
            if self.onKeyDown?(event) == true { return nil }
            return event
        }
        if let localKey { localMonitors.append(localKey) }

        let globalMouse = NSEvent.addGlobalMonitorForEvents(matching: [.leftMouseDown, .rightMouseDown]) { [weak self] event in
            if InjectedInput.isOurs(event.cgEvent) { return }
            Task { @MainActor [weak self] in self?.close() }
        }
        if let globalMouse { globalMonitors.append(globalMouse) }

        let center = NotificationCenter.default
        let names: [(Notification.Name, AnyObject?)] = [
            (NSWindow.willCloseNotification, parent),
            (NSWindow.didMoveNotification, parent),
            (NSWindow.didResizeNotification, parent),
            (NSApplication.didResignActiveNotification, NSApp),
        ]
        for (name, object) in names {
            observers.append(center.addObserver(forName: name, object: object, queue: .main) { [weak self] _ in
                Task { @MainActor [weak self] in self?.close() }
            })
        }
    }
}

private final class SeedDropdownAnchorRef {
    weak var view: NSView?
}

final class SeedDropdownAnchorView: NSView {
    override func hitTest(_ point: NSPoint) -> NSView? { nil }
}

private struct SeedDropdownAnchor: NSViewRepresentable {
    let ref: SeedDropdownAnchorRef

    func makeNSView(context: Context) -> NSView {
        let view = SeedDropdownAnchorView(frame: .zero)
        ref.view = view
        return view
    }

    func updateNSView(_ nsView: NSView, context: Context) {
        ref.view = nsView
    }
}

// MARK: - SeedSelect

@MainActor
final class SeedSelectPanelState<Value: Hashable>: ObservableObject {
    @Published var options: [SeedSelectOption<Value>]
    @Published var selection: Value
    @Published var query: String = "" {
        didSet {
            guard query != oldValue else { return }
            syncHighlightAfterFilter()
            onLayoutChange?(false)
        }
    }
    @Published var highlightedIndex: Int?
    let searchableOverride: Bool?
    let emptyText: String
    var onSelect: (Value) -> Void
    var onLayoutChange: ((Bool) -> Void)?
    private var typeAheadBuffer = ""
    private var typeAheadDate = Date.distantPast

    init(
        options: [SeedSelectOption<Value>],
        selection: Value,
        searchable: Bool?,
        emptyText: String,
        onSelect: @escaping (Value) -> Void
    ) {
        self.options = options
        self.selection = selection
        self.searchableOverride = searchable
        self.emptyText = emptyText
        self.onSelect = onSelect
        self.highlightedIndex = SeedSelectModel.initialHighlight(in: options, selection: selection)
    }

    var isSearchable: Bool {
        searchableOverride ?? (options.count >= SeedSelectModel.defaultSearchThreshold)
    }

    var filtered: [SeedSelectOption<Value>] {
        isSearchable ? SeedSelectModel.filter(options, query: query) : options
    }

    func update(options: [SeedSelectOption<Value>], selection: Value) {
        let optionsChanged = self.options != options
        guard optionsChanged || self.selection != selection else { return }
        self.options = options
        self.selection = selection
        syncHighlightAfterFilter()
        onLayoutChange?(optionsChanged)
    }

    func syncHighlightAfterFilter() {
        let current = filtered
        highlightedIndex = SeedSelectModel.initialHighlight(in: current, selection: selection)
    }

    func handleKeyDown(_ event: NSEvent, close: () -> Void) -> Bool {
        guard !SeedDropdownNavigation.hasSystemModifier(event) else { return false }
        let items = filtered
        switch event.keyCode {
        case 125: // Down arrow
            highlightedIndex = SeedSelectModel.stepIndex(in: items, from: highlightedIndex, delta: 1)
            return true
        case 126: // Up arrow
            highlightedIndex = SeedSelectModel.stepIndex(in: items, from: highlightedIndex, delta: -1)
            return true
        case 115: // Home
            highlightedIndex = SeedSelectModel.boundaryIndex(in: items, last: false)
            return true
        case 119: // End
            highlightedIndex = SeedSelectModel.boundaryIndex(in: items, last: true)
            return true
        case 36, 76: // Return / keypad Enter
            if let idx = highlightedIndex, items.indices.contains(idx), !items[idx].isDisabled {
                onSelect(items[idx].value)
            }
            close()
            return true
        case 53: // Escape
            if isSearchable && !query.isEmpty {
                query = ""
            } else {
                close()
            }
            return true
        case 48: // Tab: close dropdown and allow focus to advance in reading order
            close()
            return false
        case 49 where !isSearchable: // Space (non-searchable)
            if let idx = highlightedIndex, items.indices.contains(idx), !items[idx].isDisabled {
                onSelect(items[idx].value)
            }
            close()
            return true
        default:
            if !isSearchable,
               let chars = event.characters,
               let scalar = chars.unicodeScalars.first,
               !CharacterSet.controlCharacters.contains(scalar) {
                let now = Date()
                if now.timeIntervalSince(typeAheadDate) > 0.7 { typeAheadBuffer = "" }
                typeAheadBuffer += chars
                typeAheadDate = now
                if let idx = SeedSelectModel.typeAheadIndex(in: items, prefix: typeAheadBuffer, after: highlightedIndex) {
                    highlightedIndex = idx
                    return true
                }
            }
            return false
        }
    }
}

enum SeedSelectMetrics {
    static let triggerHeight: CGFloat = 32
    static let singleRowHeight: CGFloat = 30
    static let detailRowHeight: CGFloat = 44
    static let rowSpacing: CGFloat = 2
    static let panelPadding: CGFloat = 4
    static let searchHeaderHeight: CGFloat = 35
    static let emptyHeight: CGFloat = 44
    static let maxListHeight: CGFloat = 296

    static func listHeight<V: Hashable>(for options: [SeedSelectOption<V>]) -> CGFloat {
        guard !options.isEmpty else { return emptyHeight }
        let rowsHeight = options.reduce(CGFloat(0)) { partial, option in
            partial + (option.detail == nil ? singleRowHeight : detailRowHeight)
        }
        let spacing = CGFloat(max(0, options.count - 1)) * rowSpacing
        return min(maxListHeight, rowsHeight + spacing + panelPadding * 2)
    }

    static func panelHeight<V: Hashable>(for options: [SeedSelectOption<V>], searchable: Bool) -> CGFloat {
        (searchable ? searchHeaderHeight : 0) + listHeight(for: options)
    }

    static func preferredWidth<V: Hashable>(
        for options: [SeedSelectOption<V>],
        anchorWidth: CGFloat,
        minWidth: CGFloat?,
        maxWidth: CGFloat
    ) -> CGFloat {
        let bodyFont = NSFont.systemFont(ofSize: 13, weight: .medium)
        let monoFont = NSFont.monospacedSystemFont(ofSize: 11, weight: .medium)
        let detailFont = NSFont.systemFont(ofSize: 11, weight: .medium)
        var widest: CGFloat = 0
        for option in options {
            let font = option.monospaced ? monoFont : bodyFont
            let titleWidth = (option.title as NSString).size(withAttributes: [.font: font]).width
            let detailWidth = option.detail.map { ($0 as NSString).size(withAttributes: [.font: detailFont]).width } ?? 0
            widest = max(widest, max(titleWidth, detailWidth))
        }
        // Horizontal padding (9*2) + checkmark slot (20) + outer padding (4*2) + breathing room (10)
        let measured = ceil(widest) + 56
        let floorWidth = max(anchorWidth, minWidth ?? 0)
        return min(maxWidth, max(floorWidth, measured))
    }
}

struct SeedSelect<Value: Hashable>: View {
    private static var defaultMaxMenuWidth: CGFloat { 340 }

    let title: String
    @Binding var selection: Value
    let options: [SeedSelectOption<Value>]
    var placeholder: String = ""
    var fallbackTitle: String? = nil
    var emptyText: String = tr("暂无可选项", "No options available")
    var onOpen: (() -> Void)? = nil

    @Environment(\.isEnabled) private var enabled
    @Environment(\.onboardingStatic) private var isStatic
    @Environment(\.colorScheme) private var colorScheme
    @ViewState private var id = UUID()
    @ViewState private var anchorRef = SeedDropdownAnchorRef()
    @ViewState private var isOpen = false
    @ViewState private var isHovered = false
    @ViewState private var panelState: SeedSelectPanelState<Value>?

    init(
        _ title: String,
        selection: Binding<Value>,
        options: [SeedSelectOption<Value>],
        placeholder: String = "",
        fallbackTitle: String? = nil,
        emptyText: String = tr("暂无可选项", "No options available"),
        onOpen: (() -> Void)? = nil
    ) {
        self.title = title
        _selection = selection
        self.options = options
        self.placeholder = placeholder
        self.fallbackTitle = fallbackTitle
        self.emptyText = emptyText
        self.onOpen = onOpen
    }

    private var display: SeedSelectDisplay {
        SeedSelectModel.resolveDisplay(
            options: options,
            selection: selection,
            placeholder: placeholder,
            fallback: fallbackTitle
        )
    }

    private var borderColor: Color {
        if isOpen { return P.accent }
        if isHovered && enabled { return P.accent.opacity(0.55) }
        return Theme.Accessibility.increaseContrast ? P.ink.opacity(0.45) : P.hairlineStrong
    }

    private var borderWidth: CGFloat {
        if isOpen { return Theme.Accessibility.increaseContrast ? 1.8 : 1.4 }
        return Theme.Accessibility.increaseContrast ? 1.1 : 0.85
    }

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: Theme.Radius.field, style: .continuous)
        Button {
            toggleMenu()
        } label: {
            HStack(spacing: 8) {
                Text(verbatim: display.text)
                    .font(display.isMonospaced ? T.mono : T.body)
                    .foregroundStyle(display.isPlaceholder ? P.ink2 : P.ink)
                    .lineLimit(1)
                    .truncationMode(.middle)
                Spacer(minLength: 0)
                Image(systemName: "chevron.down")
                    .font(.system(size: 10, weight: .semibold))
                    .foregroundStyle(isOpen ? P.accent : P.ink2)
                    .rotationEffect(.degrees(isOpen ? 180 : 0))
                    .animation(Theme.Motion.snappy, value: isOpen)
                    .accessibilityHidden(true)
            }
            .padding(.leading, 11)
            .padding(.trailing, 10)
            .frame(maxWidth: .infinity)
            .frame(height: SeedSelectMetrics.triggerHeight)
            .background(P.elevated, in: shape)
            .overlay(shape.stroke(borderColor, lineWidth: borderWidth).allowsHitTesting(false))
            .shadow(color: P.shadowPaper, radius: 1, y: 1)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .opacity(enabled ? 1 : 0.50)
        .onHover { isHovered = $0 }
        .background {
            if !isStatic {
                SeedDropdownAnchor(ref: anchorRef)
            }
        }
        .onKeyPress(.downArrow) {
            guard enabled, !isOpen else { return .ignored }
            toggleMenu()
            return .handled
        }
        .onKeyPress(.upArrow) {
            guard enabled, !isOpen else { return .ignored }
            toggleMenu()
            return .handled
        }
        .onChange(of: options) { _, updated in
            panelState?.update(options: updated, selection: selection)
        }
        .onChange(of: selection) { _, updated in
            panelState?.update(options: options, selection: updated)
        }
        .onDisappear {
            if SeedDropdownCoordinator.shared.isOpen(for: id) {
                SeedDropdownCoordinator.shared.close()
            }
        }
        .accessibilityLabel(title)
        .accessibilityValue(display.text)
        .help(display.text)
    }

    private func toggleMenu() {
        guard enabled else { return }
        if SeedDropdownCoordinator.shared.isOpen(for: id) {
            SeedDropdownCoordinator.shared.close()
            return
        }
        onOpen?()
        guard let anchorView = anchorRef.view else { return }

        let model = SeedSelectPanelState(
            options: options,
            selection: selection,
            searchable: nil,
            emptyText: emptyText
        ) { chosen in
            selection = chosen
            SeedDropdownCoordinator.shared.close()
        }
        let anchorWidth = anchorView.bounds.width
        let maxWidth = Self.defaultMaxMenuWidth
        model.onLayoutChange = { [weak model] recomputeWidth in
            guard let model else { return }
            let nextHeight = SeedSelectMetrics.panelHeight(for: model.filtered, searchable: model.isSearchable)
            let nextWidth = recomputeWidth
                ? SeedSelectMetrics.preferredWidth(for: model.options, anchorWidth: anchorWidth,
                                                   minWidth: nil, maxWidth: maxWidth)
                : nil
            SeedDropdownCoordinator.shared.resize(
                height: nextHeight,
                width: nextWidth,
                allowsKeyFocus: model.isSearchable
            )
        }
        panelState = model
        isOpen = true

        let width = SeedSelectMetrics.preferredWidth(
            for: options,
            anchorWidth: anchorWidth,
            minWidth: nil,
            maxWidth: maxWidth
        )
        let height = SeedSelectMetrics.panelHeight(for: options, searchable: model.isSearchable)
        SeedDropdownCoordinator.shared.present(
            id: id,
            from: anchorView,
            preferredSize: NSSize(width: width, height: height),
            alignment: .leading,
            allowsKeyFocus: model.isSearchable,
            colorScheme: colorScheme,
            content: SeedSelectPanelContent(model: model),
            onKeyDown: { event in
                model.handleKeyDown(event) { SeedDropdownCoordinator.shared.close() }
            },
            onClose: {
                isOpen = false
                panelState = nil
            }
        )
    }
}

private extension View {
    func seedDropdownPanelSurface() -> some View {
        let shape = RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
        let strokeColor = Theme.Accessibility.increaseContrast ? P.ink.opacity(0.45) : P.hairlineStrong
        let strokeWidth: CGFloat = Theme.Accessibility.increaseContrast ? 1.2 : 0.9
        return self
            .background(P.surface, in: shape)
            .overlay(shape.inset(by: 0.5).stroke(strokeColor, lineWidth: strokeWidth).allowsHitTesting(false))
            .clipShape(shape)
            .font(T.body)
            .foregroundStyle(P.ink)
    }
}

private struct SeedSelectPanelContent<Value: Hashable>: View {
    @ObservedObject var model: SeedSelectPanelState<Value>
    @FocusState private var searchFocused: Bool

    var body: some View {
        VStack(spacing: 0) {
            if model.isSearchable {
                HStack(spacing: 6) {
                    Image(systemName: "magnifyingglass")
                        .font(.system(size: 11, weight: .medium))
                        .foregroundStyle(P.ink3)
                        .accessibilityHidden(true)
                    TextField(tr("筛选…", "Filter…"), text: $model.query)
                        .textFieldStyle(.plain)
                        .font(T.callout)
                        .foregroundStyle(P.ink)
                        .focused($searchFocused)
                    if !model.query.isEmpty {
                        Button {
                            model.query = ""
                        } label: {
                            Image(systemName: "xmark.circle.fill")
                                .font(.system(size: 14))
                                .foregroundStyle(P.ink3)
                                .frame(width: 28, height: 28)
                                .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel(tr("清除筛选", "Clear filter"))
                    }
                }
                .padding(.leading, 10)
                .padding(.trailing, model.query.isEmpty ? 10 : 3)
                .frame(height: SeedSelectMetrics.searchHeaderHeight - 1)
                Rectangle().fill(P.hairline).frame(height: 1)
            }

            let items = model.filtered
            if items.isEmpty {
                Text(model.query.isEmpty ? model.emptyText : tr("没有匹配项", "No matches"))
                    .font(T.callout)
                    .foregroundStyle(P.ink2)
                    .frame(maxWidth: .infinity, minHeight: SeedSelectMetrics.emptyHeight)
                    .padding(.horizontal, 12)
            } else {
                ScrollViewReader { proxy in
                    ScrollView(.vertical) {
                        LazyVStack(spacing: SeedSelectMetrics.rowSpacing) {
                            ForEach(Array(items.enumerated()), id: \.offset) { index, option in
                                optionRow(option, index: index)
                                    .id(index)
                            }
                        }
                        .padding(SeedSelectMetrics.panelPadding)
                    }
                    .scrollBounceBehavior(.basedOnSize)
                    .onAppear {
                        if let initial = model.highlightedIndex {
                            proxy.scrollTo(initial, anchor: .center)
                        }
                        if model.isSearchable {
                            DispatchQueue.main.async { searchFocused = true }
                        }
                    }
                    .onChange(of: model.highlightedIndex) { _, target in
                        guard let target else { return }
                        if Theme.Motion.reduce {
                            proxy.scrollTo(target)
                        } else {
                            withAnimation(.easeOut(duration: 0.12)) { proxy.scrollTo(target) }
                        }
                    }
                }
            }
        }
        .seedDropdownPanelSurface()
    }

    private func optionRow(_ option: SeedSelectOption<Value>, index: Int) -> some View {
        let isSelected = option.value == model.selection
        let isHighlighted = model.highlightedIndex == index && !option.isDisabled
        let rowShape = RoundedRectangle(cornerRadius: Theme.Radius.segment, style: .continuous)

        return Button {
            guard !option.isDisabled else { return }
            model.onSelect(option.value)
        } label: {
            HStack(spacing: 8) {
                VStack(alignment: .leading, spacing: 2) {
                    Text(verbatim: option.title)
                        .font(option.monospaced ? T.mono : .system(size: 13, weight: isSelected ? .medium : .regular))
                        .foregroundStyle(option.isDisabled ? P.ink3 : isSelected ? P.accent : P.ink)
                        .lineLimit(1)
                        .truncationMode(.middle)
                    if let detail = option.detail {
                        Text(verbatim: detail)
                            .font(T.caption)
                            .foregroundStyle(option.isDisabled ? P.ink3 : isSelected ? P.accent : P.ink2)
                            .lineLimit(1)
                            .truncationMode(.tail)
                    }
                }
                Spacer(minLength: 4)
                if isSelected {
                    Image(systemName: "checkmark")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(P.accent)
                        .accessibilityHidden(true)
                }
            }
            .padding(.horizontal, 9)
            .padding(.vertical, option.detail == nil ? 0 : 5)
            .frame(
                maxWidth: .infinity,
                minHeight: option.detail == nil ? SeedSelectMetrics.singleRowHeight : SeedSelectMetrics.detailRowHeight,
                alignment: .leading
            )
            .background {
                if isSelected {
                    rowShape.fill(P.tint)
                    if isHighlighted {
                        rowShape.stroke(P.accent.opacity(0.35), lineWidth: 0.8)
                    }
                } else if isHighlighted {
                    rowShape.fill(P.quiet)
                }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(option.isDisabled)
        .onHover { hovering in
            if hovering && !option.isDisabled {
                model.highlightedIndex = index
            } else if !hovering && model.highlightedIndex == index {
                model.highlightedIndex = nil
            }
        }
        .accessibilityLabel(option.detail.map { "\(option.title)，\($0)" } ?? option.title)
        .accessibilityAddTraits(isSelected ? .isSelected : [])
    }
}

// MARK: - SeedMenu (Action Dropdown Menu)

@MainActor
final class SeedMenuPanelState: ObservableObject {
    let sections: [SeedMenuSection]
    @Published var highlightedFlatIndex: Int?
    let flatItems: [SeedMenuItem]

    init(sections: [SeedMenuSection]) {
        let nonEmpty = sections.filter { !$0.items.isEmpty }
        self.sections = nonEmpty
        self.flatItems = nonEmpty.flatMap(\.items)
        self.highlightedFlatIndex = nil
    }

    func handleKeyDown(_ event: NSEvent, close: () -> Void) -> Bool {
        guard !SeedDropdownNavigation.hasSystemModifier(event) else { return false }
        switch event.keyCode {
        case 125: // Down
            highlightedFlatIndex = nextEnabled(from: highlightedFlatIndex, delta: 1)
            return true
        case 126: // Up
            highlightedFlatIndex = nextEnabled(from: highlightedFlatIndex, delta: -1)
            return true
        case 36, 76, 49: // Return / Enter / Space
            if let idx = highlightedFlatIndex, flatItems.indices.contains(idx), !flatItems[idx].isDisabled {
                let action = flatItems[idx].action
                close()
                action()
            } else {
                close()
            }
            return true
        case 53: // Escape
            close()
            return true
        case 48: // Tab: close menu and let focus advance
            close()
            return false
        default:
            return false
        }
    }

    private func nextEnabled(from current: Int?, delta: Int) -> Int? {
        SeedDropdownNavigation.stepIndex(
            count: flatItems.count,
            isDisabled: { flatItems[$0].isDisabled },
            from: current,
            delta: delta
        )
    }
}

struct SeedMenu<Label: View>: View {
    let alignment: SeedDropdownPlacement.HorizontalAlignment
    let minWidth: CGFloat
    let maxWidth: CGFloat
    let verticalGap: CGFloat
    let sections: () -> [SeedMenuSection]
    let label: () -> Label

    @Environment(\.onboardingStatic) private var isStatic
    @Environment(\.colorScheme) private var colorScheme
    @ViewState private var id = UUID()
    @ViewState private var anchorRef = SeedDropdownAnchorRef()

    init(
        alignment: SeedDropdownPlacement.HorizontalAlignment = .trailing,
        minWidth: CGFloat = 220,
        maxWidth: CGFloat = 310,
        verticalGap: CGFloat = 4,
        sections: @escaping () -> [SeedMenuSection],
        @ViewBuilder label: @escaping () -> Label
    ) {
        self.alignment = alignment
        self.minWidth = minWidth
        self.maxWidth = maxWidth
        self.verticalGap = verticalGap
        self.sections = sections
        self.label = label
    }

    var body: some View {
        Button {
            toggleMenu()
        } label: {
            label()
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .background {
            if !isStatic {
                SeedDropdownAnchor(ref: anchorRef)
            }
        }
        .onDisappear {
            if SeedDropdownCoordinator.shared.isOpen(for: id) {
                SeedDropdownCoordinator.shared.close()
            }
        }
    }

    private func toggleMenu() {
        if SeedDropdownCoordinator.shared.isOpen(for: id) {
            SeedDropdownCoordinator.shared.close()
            return
        }
        guard let anchorView = anchorRef.view else { return }

        let built = sections().filter { !$0.items.isEmpty }
        guard !built.isEmpty else { return }
        let model = SeedMenuPanelState(sections: built)

        let size = Self.measure(sections: built, minWidth: minWidth, maxWidth: maxWidth)
        SeedDropdownCoordinator.shared.present(
            id: id,
            from: anchorView,
            preferredSize: size,
            alignment: alignment,
            gap: verticalGap,
            allowsKeyFocus: true,
            colorScheme: colorScheme,
            content: SeedMenuPanelContent(model: model) { action in
                SeedDropdownCoordinator.shared.close()
                action()
            },
            onKeyDown: { event in
                model.handleKeyDown(event) { SeedDropdownCoordinator.shared.close() }
            },
            onClose: {}
        )
    }

    static func measure(sections: [SeedMenuSection], minWidth: CGFloat, maxWidth: CGFloat) -> NSSize {
        let titleFont = NSFont.systemFont(ofSize: 13, weight: .medium)
        let detailFont = NSFont.systemFont(ofSize: 11, weight: .regular)
        var widest: CGFloat = 0
        var height: CGFloat = SeedSelectMetrics.panelPadding * 2
        for (sectionIdx, section) in sections.enumerated() {
            if sectionIdx > 0 { height += 9 } // divider + vertical margin
            for (itemIdx, item) in section.items.enumerated() {
                let tw = (item.title as NSString).size(withAttributes: [.font: titleFont]).width
                let dw = item.detail.map { ($0 as NSString).size(withAttributes: [.font: detailFont]).width } ?? 0
                widest = max(widest, max(tw, dw))
                height += item.detail == nil ? 30 : 44
                if itemIdx > 0 { height += 2 }
            }
        }
        // Leading icon (16+8) + horizontal padding (18) + trailing check (20) + outer padding (8) + breathing (12)
        let width = min(maxWidth, max(minWidth, ceil(widest) + 82))
        return NSSize(width: width, height: min(440, height))
    }
}

private struct SeedMenuPanelContent: View {
    @ObservedObject var model: SeedMenuPanelState
    let trigger: (@escaping () -> Void) -> Void

    var body: some View {
        ScrollViewReader { proxy in
            ScrollView(.vertical) {
                VStack(alignment: .leading, spacing: 0) {
                    ForEach(Array(model.sections.enumerated()), id: \.offset) { sectionIdx, section in
                        let base = sectionStartIndex(sectionIdx)
                        if sectionIdx > 0 {
                            Rectangle()
                                .fill(P.hairline)
                                .frame(height: 1)
                                .padding(.horizontal, 8)
                                .padding(.vertical, 4)
                        }
                        VStack(spacing: 2) {
                            ForEach(Array(section.items.enumerated()), id: \.element.id) { offset, item in
                                let flatIndex = base + offset
                                menuRow(item, flatIndex: flatIndex)
                                    .id(flatIndex)
                            }
                        }
                    }
                }
                .padding(SeedSelectMetrics.panelPadding)
            }
            .scrollBounceBehavior(.basedOnSize)
            .onChange(of: model.highlightedFlatIndex) { _, target in
                guard let target else { return }
                if Theme.Motion.reduce {
                    proxy.scrollTo(target)
                } else {
                    withAnimation(.easeOut(duration: 0.12)) { proxy.scrollTo(target) }
                }
            }
        }
        .seedDropdownPanelSurface()
    }

    private func sectionStartIndex(_ sectionIdx: Int) -> Int {
        model.sections.prefix(sectionIdx).reduce(0) { $0 + $1.items.count }
    }

    private func menuRow(_ item: SeedMenuItem, flatIndex: Int) -> some View {
        let highlighted = model.highlightedFlatIndex == flatIndex && !item.isDisabled
        let rowShape = RoundedRectangle(cornerRadius: Theme.Radius.segment, style: .continuous)
        let titleColor: Color = item.isDisabled ? P.ink3
            : item.isDestructive ? P.danger
            : item.isSelected ? P.accent : P.ink
        let iconColor: Color = item.isDisabled ? P.ink3
            : item.isDestructive ? P.danger
            : item.isSelected ? P.accent : P.ink2

        return Button {
            guard !item.isDisabled else { return }
            trigger(item.action)
        } label: {
            HStack(spacing: 8) {
                if let symbol = item.symbol {
                    Image(systemName: symbol)
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(iconColor)
                        .frame(width: 16, alignment: .center)
                        .accessibilityHidden(true)
                }
                VStack(alignment: .leading, spacing: 2) {
                    Text(verbatim: item.title)
                        .font(.system(size: 13, weight: item.isSelected ? .medium : .regular))
                        .foregroundStyle(titleColor)
                        .lineLimit(1)
                        .truncationMode(.middle)
                    if let detail = item.detail {
                        Text(verbatim: detail)
                            .font(T.caption)
                            .foregroundStyle(item.isDisabled ? P.ink3 : item.isSelected ? P.accent : P.ink2)
                            .lineLimit(1)
                            .truncationMode(.tail)
                    }
                }
                Spacer(minLength: 4)
                if item.isSelected {
                    Image(systemName: "checkmark")
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(P.accent)
                        .accessibilityHidden(true)
                }
            }
            .padding(.horizontal, 9)
            .padding(.vertical, item.detail == nil ? 0 : 5)
            .frame(maxWidth: .infinity, minHeight: item.detail == nil ? 30 : 44, alignment: .leading)
            .background {
                if item.isSelected {
                    rowShape.fill(P.tint)
                    if highlighted {
                        rowShape.stroke(P.accent.opacity(0.35), lineWidth: 0.8)
                    }
                } else if highlighted {
                    rowShape.fill(item.isDestructive ? P.negative : P.quiet)
                }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(item.isDisabled)
        .onHover { hovering in
            if hovering && !item.isDisabled {
                model.highlightedFlatIndex = flatIndex
            } else if !hovering && model.highlightedFlatIndex == flatIndex {
                model.highlightedFlatIndex = nil
            }
        }
        .accessibilityLabel(item.detail.map { "\(item.title)，\($0)" } ?? item.title)
        .accessibilityAddTraits(item.isSelected ? .isSelected : [])
    }
}

// MARK: - Catalog / Visual Regression Preview

struct SeedSelectShowcase: View {
    let sampleApps = ["备忘录", "访达", "飞书", "微信", "Safari 浏览器", "日历", "终端", "邮件", "音乐", "提醒事项"]

    var body: some View {
        let model = SeedSelectPanelState(
            options: sampleApps.map { SeedSelectOption($0, title: $0) },
            selection: "飞书",
            searchable: true,
            emptyText: tr("未检测到正在运行的应用", "No running apps found"),
            onSelect: { _ in }
        )
        let shortModel = SeedSelectPanelState(
            options: [
                SeedSelectOption("ark", title: tr("火山方舟", "Volcengine Ark")),
                SeedSelectOption("openai", title: "OpenAI"),
                SeedSelectOption("anthropic", title: "Anthropic"),
                SeedSelectOption("local", title: tr("本地模型 (Ollama)", "Local (Ollama)"), detail: tr("仅本机处理", "On this Mac")),
                SeedSelectOption("offline", title: tr("已断开的显示器 · 2", "Disconnected · 2"), isDisabled: true),
            ],
            selection: "local",
            searchable: false,
            emptyText: "",
            onSelect: { _ in }
        )
        let menuSections = [
            SeedMenuSection([
                SeedMenuItem(title: tr("预演", "Dry run"), detail: tr("先看模拟步骤，不会实际点击或输入。", "Preview the steps without sending input."), symbol: "play.rectangle", action: {}),
                SeedMenuItem(title: tr("后台", "Background"), detail: tr("在共享应用内操作，鼠标留给你。", "Acts in the shared app without moving your pointer."), symbol: "square.on.square", isSelected: true, action: {}),
                SeedMenuItem(title: tr("前台", "Drive"), detail: tr("请先在安全设置中允许前台控制", "Enable Drive in Safety settings first"), symbol: "lock", action: {}),
            ]),
            SeedMenuSection([
                SeedMenuItem(title: tr("共享范围：整个屏幕", "Scope: Entire screen"), symbol: "display", action: {}),
            ]),
            SeedMenuSection([
                SeedMenuItem(title: tr("设置…", "Settings…"), symbol: "slider.horizontal.3", action: {}),
                SeedMenuItem(title: tr("退出 StarDive", "Quit StarDive"), symbol: "power", isDestructive: true, action: {}),
            ]),
        ]
        let menuModel = SeedMenuPanelState(sections: menuSections)
        let menuSize = SeedMenu<EmptyView>.measure(sections: menuSections, minWidth: 236, maxWidth: 300)
        return HStack(alignment: .top, spacing: 24) {
            VStack(alignment: .leading, spacing: 6) {
                Text(tr("应用选择（长列表含筛选）", "Running apps (searchable)")).font(T.label).foregroundStyle(P.ink2)
                SeedSelect(tr("应用", "App"), selection: .constant("飞书"),
                           options: sampleApps.map { SeedSelectOption($0, title: $0) })
                    .frame(width: 240)
                SeedSelectPanelContent(model: model)
                    .frame(width: 240, height: SeedSelectMetrics.panelHeight(for: model.options, searchable: true))
                    .shadow(color: P.shadow, radius: 10, y: 4)
            }
            VStack(alignment: .leading, spacing: 6) {
                Text(tr("服务商与禁用项（短列表）", "Providers & disabled item")).font(T.label).foregroundStyle(P.ink2)
                SeedSelect(tr("应用", "App"), selection: .constant(""),
                           options: [], placeholder: tr("选择正在运行的应用", "Choose a running app"))
                    .frame(width: 240)
                SeedSelectPanelContent(model: shortModel)
                    .frame(width: 240, height: SeedSelectMetrics.panelHeight(for: shortModel.options, searchable: false))
                    .shadow(color: P.shadow, radius: 10, y: 4)
            }
            VStack(alignment: .leading, spacing: 6) {
                Text(tr("小岛操作菜单", "Island action menu")).font(T.label).foregroundStyle(P.ink2)
                SeedMenuPanelContent(model: menuModel, trigger: { _ in })
                    .frame(width: menuSize.width, height: menuSize.height)
                    .shadow(color: P.shadow, radius: 10, y: 4)
            }
        }
        .padding(24)
        .background(P.surfaceSunken)
        .font(T.body)
        .foregroundStyle(P.ink)
    }
}
