import ApplicationServices
import Foundation

/// Inspect the bound menu without showing it or sending a global shortcut.
enum FolderMenu {
    case unavailable(String)
    case readFailed(AXError)
    case available(recheck: () -> Bool, press: () -> AXError)

    struct Item {
        let title: String
        let key: String
        let modifiers: Int?
        let enabled: Bool?
        let pressable: Bool

        var isO: Bool { key == "O" || key == "o" }
        // AXMenuItemCmdModifiers implicitly includes Command unless the
        // no-command bit is set. Zero means Command and no other modifier.
        var isCommandO: Bool { isO && modifiers == 0 }
    }

    static func refusal(_ items: [Item]) -> String? {
        if items.contains(where: { $0.isO && $0.modifiers == nil }) { return "menu_modifiers_unknown" }
        let matches = items.filter(\.isCommandO)
        guard let match = matches.first else { return "menu_missing" }
        guard matches.count == 1 else { return "menu_ambiguous" }
        // Users can remap shortcuts. Never infer the command from its key alone.
        guard isOpenTitle(match.title) else { return "menu_command_mismatch" }
        guard let enabled = match.enabled else { return "menu_read_failed" }
        guard enabled else { return "menu_disabled" }
        return match.pressable ? nil : "menu_no_press"
    }

    private static func isOpenTitle(_ title: String) -> Bool {
        ["Open", "打开", "打開"].contains(title)
    }

    static func modifiersClear() -> Bool {
        CGEventSource.flagsState(.combinedSessionState)
            .intersection([.maskCommand, .maskControl, .maskAlternate, .maskShift]).isEmpty
    }

    static func lookup(_ pid: pid_t) -> FolderMenu {
        guard modifiersClear() else {
            return .unavailable("menu_modifier_held")
        }
        let app = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(app.element, 0.15)
        let windows = app.windows.filter { $0.subrole == kAXStandardWindowSubrole }
        guard windows.count == 1, let focused = app.node(kAXFocusedWindowAttribute),
              CFEqual(windows[0].element, focused.element) else { return .unavailable("menu_window_ambiguous") }
        guard let bar = app.node(kAXMenuBarAttribute), bar.pid == pid else { return .unavailable("menu_no_bar") }
        let top = bar.children.filter { $0.role == kAXMenuBarItemRole && $0.pid == pid }
        guard !top.isEmpty, top.count <= 32 else { return .unavailable("menu_no_bar") }
        var candidates: [(AXNode, Item, AXError)] = []
        for root in top {
            guard let menu = root.children.first(where: { $0.role == kAXMenuRole && $0.pid == pid }) else { continue }
            let children = menu.children
            guard children.count <= 256 else { return .unavailable("menu_ambiguous") }
            for node in children {
                guard let key = node.string(kAXMenuItemCmdCharAttribute), key == "o" || key == "O" else { continue }
                guard node.pid == pid, node.role == kAXMenuItemRole else { return .unavailable("menu_changed") }
                let flags = (node.attr(kAXMenuItemCmdModifiersAttribute) as? NSNumber)?.intValue
                var value: CFTypeRef?
                let status = AXUIElementCopyAttributeValue(node.element, kAXEnabledAttribute as CFString, &value)
                let enabled = status == .success ? value as? Bool : nil
                let pressable = node.actions.contains(kAXPressAction)
                candidates.append((node, Item(title: node.title, key: key, modifiers: flags,
                                              enabled: enabled, pressable: pressable), status))
            }
        }
        if let reason = refusal(candidates.map(\.1)) {
            if reason == "menu_read_failed", let match = candidates.first(where: { $0.1.isCommandO }) {
                return .readFailed(match.2)
            }
            return .unavailable(reason)
        }
        guard let item = candidates.first(where: { $0.1.isCommandO })?.0 else { return .unavailable("menu_missing") }
        return .available(recheck: {
            let visible = app.windows.filter { $0.subrole == kAXStandardWindowSubrole }
            guard visible.count == 1, CFEqual(visible[0].element, focused.element),
                  let current = app.node(kAXFocusedWindowAttribute), CFEqual(current.element, focused.element),
                  item.pid == pid, item.role == kAXMenuItemRole, isOpenTitle(item.title),
                  let key = item.string(kAXMenuItemCmdCharAttribute), key == "o" || key == "O",
                  (item.attr(kAXMenuItemCmdModifiersAttribute) as? NSNumber)?.intValue == 0,
                  item.attr(kAXEnabledAttribute) as? Bool == true,
                  item.actions.contains(kAXPressAction), modifiersClear() else { return false }
            return true
        }, press: {
            AXUIElementPerformAction(item.element, kAXPressAction as CFString)
        })
    }
}
