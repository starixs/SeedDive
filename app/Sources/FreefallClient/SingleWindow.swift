import ApplicationServices
import Foundation
import FreefallCore

/// Local evidence for the AX table of one shared frame. The capture can
/// include helper surfaces that are not standard accessibility windows.
struct SingleWindow {
    let target: ProcessIdentity
    let stillFocused: () -> Bool

    static func read(_ target: ProcessIdentity, display: DisplayGeometry) -> SingleWindow? {
        let app = AXNode.application(pid: target.pid)
        AXUIElementSetMessagingTimeout(app.element, 0.15)
        let area = CGRect(x: display.x, y: display.y, width: display.widthPt, height: display.heightPt)
        guard let (window, frame) = standardWindow(app), area.intersects(frame), let focus = app.focused,
              permitsFocus(focus, in: window, pid: target.pid) else { return nil }
        return SingleWindow(target: target) {
            guard let (current, rect) = standardWindow(app), rect == frame,
                  CFEqual(current.element, window.element), let now = app.focused,
                  CFEqual(now.element, focus.element), permitsFocus(now, in: current, pid: target.pid)
            else { return false }
            return FolderMenu.modifiersClear()
        }
    }

    /// Private background tasks may overlap an unrelated keyboard shortcut.
    /// Do not press through a held modifier. The original frame deadline and
    /// takeover token still apply, and all focus checks run after this wait.
    static func waitForPlainKey(modifiersClear: () -> Bool = FolderMenu.modifiersClear,
                                allowed: () -> Bool, yield: () -> Void = { Thread.sleep(forTimeInterval: 0.02) }) -> Bool {
        while allowed() {
            if modifiersClear() { return true }
            yield()
        }
        return false
    }

    struct Window {
        let subrole: String
        let minimized: Bool?
        let frame: CGRect?
    }

    static func uniqueIndex(_ windows: [Window], visible: [CGRect]) -> Int? {
        var result: Int?
        for (index, window) in windows.enumerated() {
            guard !window.subrole.isEmpty, ElementContext.layer(role: "AXWindow", subrole: window.subrole) == nil
            else { return nil }
            guard window.subrole == kAXStandardWindowSubrole, window.minimized != true else { continue }
            guard window.minimized == false, let frame = window.frame, !frame.isEmpty else { return nil }
            guard visible.contains(frame) else { continue }
            guard result == nil else { return nil }
            result = index
        }
        return result
    }

    private static func standardWindow(_ app: AXNode) -> (AXNode, CGRect)? {
        let windows = app.windows
        let candidates = windows.map { window in
            let a = window.attributes([kAXSubroleAttribute, kAXMinimizedAttribute, kAXPositionAttribute, kAXSizeAttribute])
            return Window(subrole: a.string(kAXSubroleAttribute) ?? "",
                          minimized: a.values[kAXMinimizedAttribute] as? Bool, frame: a.frame)
        }
        let visible = ScreenCapturer.windowBounds(pid: app.pid).map { CGRect(x: $0.x, y: $0.y, width: $0.w, height: $0.h) }
        guard let i = uniqueIndex(candidates, visible: visible), let frame = candidates[i].frame,
              windows[i].pid == app.pid, windows[i].role == kAXWindowRole,
              windows[i].attr(kAXModalAttribute) as? Bool != true,
              let focused = app.node(kAXFocusedWindowAttribute), CFEqual(focused.element, windows[i].element)
        else { return nil }
        return (windows[i], frame)
    }

    static func permitsRole(_ role: String, subrole: String, editable: Bool) -> Bool {
        !role.isEmpty && role != "AXUnknown" && !editable && !AXNode.textRoles.contains(role)
            && !ElementContext.isSecure(role: role, subrole: subrole)
            && ElementContext.layer(role: role, subrole: subrole) == nil
    }

    private static func permitsFocus(_ focus: AXNode, in window: AXNode, pid: pid_t) -> Bool {
        guard focus.pid == pid, let owner = focus.node(kAXWindowAttribute),
              CFEqual(owner.element, window.element) else { return false }
        var node = focus
        for _ in 0..<32 {
            if CFEqual(node.element, window.element) { return true }
            let properties = node.attributes([kAXRoleAttribute, kAXSubroleAttribute, "AXEditable"])
            guard node.pid == pid,
                  permitsRole(properties.string(kAXRoleAttribute) ?? "", subrole: properties.string(kAXSubroleAttribute) ?? "",
                              editable: properties.values["AXEditable"] as? Bool == true),
                  let parent = node.parent else { return false }
            node = parent
        }
        return false
    }
}
