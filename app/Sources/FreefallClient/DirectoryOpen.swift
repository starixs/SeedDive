import AppKit
import ApplicationServices
import Foundation
import FreefallCore

extension Executor {
    struct FileRowHit {
        let pid: pid_t
        let frame: CGRect
        let enabled: Bool
        let stillMatches: () -> Bool
        let select: () -> Bool
        let readyForKeys: () -> Bool
        var listFocused: () -> Bool = { false }
        var isDirectoryTarget = false
        var windowMain: () -> Bool? = { nil }
    }

    static func isFolderGesture(_ command: Command) -> Bool {
        switch command {
        case .double, .click(_, _, .left, 2): return true
        default: return false
        }
    }

    static func openAction(_ url: URL, name: String, actions: [String]) -> String? {
        guard url.isFileURL, url.hasDirectoryPath, url.lastPathComponent == name else { return nil }
        return actions.first { $0 == "AXOpenFinderItem" || $0 == "AXOpen" }
    }

    static func isFileRow(_ url: URL, actions: [String]) -> Bool {
        url.isFileURL && actions.contains { $0 == "AXOpen" || $0 == "AXOpenFinderItem" }
    }

    // A window's bounding rectangle can cover an entire display while it
    // ignores clicks. Ask the window server which window would take the down.
    // Do not exclude any window, including our own stop and approval controls.
    static func receivesFolderClick(_ point: CGPoint, window: Int, target: pid_t,
                                    windows: [[String: Any]], interactive: [CGRect]) -> Bool {
        guard window > 0, !interactive.contains(where: { $0.contains(point) }),
              let row = windows.first(where: { ($0[kCGWindowNumber as String] as? Int) == window }),
              (row[kCGWindowLayer as String] as? Int) == 0,
              (row[kCGWindowOwnerPID as String] as? Int) == Int(target) else { return false }
        return true
    }

    static func folderReceiver(_ point: CGPoint, target: pid_t) -> Int? {
        let number = NSWindow.windowNumber(at: Displays.toAppKit(point), belowWindowWithWindowNumber: 0)
        guard number > 0, let id = CGWindowID(exactly: number),
              let info = CGWindowListCopyWindowInfo(.optionIncludingWindow, id) as? [[String: Any]],
              receivesFolderClick(point, window: number, target: target, windows: info,
                                  interactive: OwnWindows.snapshot().takingClicks) else { return nil }
        return number
    }

    static func boundFolderHit(_ folder: ElementEntry<AXNode>, pid: pid_t, point: CGPoint) -> FileRowHit? {
        guard folder.snapshot.pid == pid, let name = folder.info.value, !name.isEmpty,
              folder.ref.value == name,
              ElementCheck.changed(folder.snapshot, ElementReader.snapshot(folder.ref)) == nil else { return nil }
        return fileRowHit(pid: pid, point: point, expected: folder.ref, folderName: name)
    }

    // Only the exact list item can supply the action. Never open its URL
    // ourselves or search a different window by filename.
    static func fileRowHit(pid: pid_t, point: CGPoint, expected: AXNode? = nil,
                           folderName: String? = nil) -> FileRowHit? {
        let app = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(app.element, 0.15)
        guard let hit = app.element(at: point), hit.pid == pid, hit.role == kAXTextFieldRole,
              expected.map({ CFEqual($0.element, hit.element) }) ?? true,
              let cell = hit.parent, cell.role == kAXCellRole,
              let row = cell.parent, row.role == kAXRowRole,
              let list = row.parent, list.pid == pid, [kAXTableRole, kAXOutlineRole].contains(list.role),
              let window = hit.node(kAXWindowAttribute), let frame = hit.frame,
              let url = hit.attr(kAXURLAttribute) as? URL, isFileRow(url, actions: hit.actions) else { return nil }
        // An AX open action can operate on the selection. Never pass it a
        // second item, or treat a focused filename editor as a selected row.
        func selectedAlone() -> Bool {
            guard let rows = list.attr(kAXSelectedRowsAttribute) as? [AXUIElement], rows.count == 1 else { return false }
            return CFEqual(rows[0], row.element)
        }
        func listFocused() -> Bool {
            guard let front = app.node(kAXFocusedWindowAttribute), CFEqual(front.element, window.element),
                  let focus = app.focused, focus.pid == pid else { return false }
            return CFEqual(focus.element, list.element) || CFEqual(focus.element, row.element)
        }
        let action = folderName.flatMap { openAction(url, name: $0, actions: hit.actions) }
        if folderName != nil && action == nil { return nil }
        return FileRowHit(pid: pid, frame: frame, enabled: hit.enabled, stillMatches: {
            guard let current = app.element(at: point), CFEqual(current.element, hit.element),
                  current.pid == pid, current.enabled, current.frame?.contains(point) == true,
                  let currentWindow = current.node(kAXWindowAttribute), CFEqual(currentWindow.element, window.element),
                  current.attr(kAXURLAttribute) as? URL == url else { return false }
            if let folderName, let action {
                return current.value == folderName && current.actions.contains(action)
            }
            return true
        }, select: {
            if selectedAlone() { return true }
            guard list.isSettable(kAXSelectedRowsAttribute) else { return false }
            list.set(kAXSelectedRowsAttribute, [row.element] as CFArray)
            return selectedAlone()
        }, readyForKeys: {
            listFocused() && selectedAlone()
        }, listFocused: listFocused, isDirectoryTarget: action != nil,
           windowMain: { window.attr(kAXMainAttribute) as? Bool })
    }

    // The caller has explicitly requested a result, not a physical gesture.
    // Once selected, never switch channels or leave a shortcut proof behind.
    func openFolder(_ hit: FileRowHit, at point: CGPoint, target: ProcessIdentity,
                    menu: () -> FolderMenu) -> ExecOutcome {
        func stillBound() -> Bool {
            !cancelled && boundTarget() == target && targetAlive(target) && !cancelled
        }
        func matches() -> Bool {
            !cancelled && hit.pid == target.pid && hit.enabled && hit.frame.contains(point)
                && boundTarget() == target && targetAlive(target) && hit.stillMatches() && !cancelled
        }
        func refuse(_ error: String, _ reason: String, via: String = "none") -> ExecOutcome {
            ExecOutcome(ok: false, error: error, via: via, observed: ["ax_result": reason], cursor: point)
        }
        guard hit.isDirectoryTarget, matches() else { return refuse("stale_target", "invalid_element") }
        guard hit.listFocused(), !cancelled else { return refuse("selection_unverified", "list_not_focused") }
        guard hit.select() else { return refuse("selection_unverified", "selection_unverified", via: "ax-value") }
        guard matches() else { return refuse("stale_target", "row_changed", via: "ax-value") }
        guard hit.readyForKeys(), stillBound() else {
            return refuse("selection_unverified", "selection_changed", via: "ax-value")
        }
        // This proves the selection at lookup, not delivery of the open command.
        var diagnostics = ["front": frontmostPID() == target.pid ? "1" : "0", "row_verified": "1"]
        if let main = hit.windowMain() { diagnostics["window_main"] = main ? "1" : "0" }
        func menuFailure(_ reason: String, state: String, code: AXError? = nil) -> ExecOutcome {
            diagnostics["ax_result"] = reason
            diagnostics["menu_state"] = state
            if let code { diagnostics["ax_code"] = String(code.rawValue) }
            return ExecOutcome(ok: false, error: "selection_unverified", via: "ax-value",
                               observed: diagnostics, cursor: point)
        }
        guard stillBound() else {
            return refuse("stale_target", "row_changed", via: "ax-value")
        }
        // Bounded read-only menu-state recheck when Finder starts with no row selected
        // and transiently reports File -> Open (⌘O) disabled right after AXSelectedRows updates.
        // Never re-selects the row, never replays input, and never retries non-transient failures.
        let stepUs = max(useconds_t(1_000), folderMenuSettleStepUs)
        let budget = max(0.0, folderMenuSettleTimeout)
        let maxPolls = budget > 0 ? max(1, Int((budget * 1_000_000.0 / Double(stepUs)).rounded(.up)) + 1) : 1
        let deadline = clock.now() + budget
        var polls = 0
        let front: Bool
        let perform: () -> AXError
        pollLoop: while true {
            if let veto = activePreDispatchCheck?() {
                return refuse(veto, "final_review_vetoed", via: "ax-value")
            }
            guard !cancelled, stillBound() else {
                return refuse("stale_target", "row_changed", via: "ax-value")
            }
            polls += 1
            if polls > 1 {
                guard matches(), hit.readyForKeys(), held.isEmpty, stillBound() else {
                    return refuse("selection_unverified", "selection_changed", via: "ax-value")
                }
            }
            switch menu() {
            case .readFailed(let code):
                // AX can return success without a usable Boolean. Do not log a success code for a failed read.
                if polls > 1 { diagnostics["menu_polls"] = String(polls) }
                return menuFailure("menu_read_failed", state: "unknown", code: code == .success ? nil : code)
            case .unavailable(let reason):
                if reason == "menu_disabled", polls < maxPolls, clock.now() < deadline {
                    folderMenuSleep(stepUs)
                    if let veto = activePreDispatchCheck?() {
                        return refuse(veto, "final_review_vetoed", via: "ax-value")
                    }
                    guard !cancelled, stillBound() else {
                        return refuse("stale_target", "row_changed", via: "ax-value")
                    }
                    guard matches(), hit.readyForKeys(), held.isEmpty, stillBound() else {
                        return refuse("selection_unverified", "selection_changed", via: "ax-value")
                    }
                    continue pollLoop
                }
                if polls > 1 { diagnostics["menu_polls"] = String(polls) }
                let state = switch reason {
                case "menu_disabled": "disabled"
                case "menu_no_press": "enabled"
                default: "unknown"
                }
                return menuFailure(reason, state: state)
            case .available(let recheck, let press):
                if polls > 1 { diagnostics["menu_polls"] = String(polls) }
                // Do not put a diagnostic read between the final target checks and AXPress.
                front = frontmostPID() == target.pid
                guard !cancelled, recheck() else { return menuFailure("menu_changed", state: "unknown") }
                perform = press
                break pollLoop
            }
        }
        if let veto = activePreDispatchCheck?() {
            return refuse(veto, "final_review_vetoed", via: "ax-value")
        }
        // Never press a menu item for a selection that changed during discovery.
        guard matches(), hit.readyForKeys(), held.isEmpty, stillBound() else {
            return refuse("selection_unverified", "selection_changed", via: "ax-value")
        }
        let time = clock.now()
        guard !cancelled else { return refuse("stale_target", "row_changed", via: "ax-value") }
        let result = perform()
        let label: String
        switch result {
        case .success: label = "success"
        case .cannotComplete: label = "cannot_complete"
        case .actionUnsupported: label = "unsupported"
        case .invalidUIElement: label = "invalid_element"
        case .apiDisabled: label = "api_disabled"
        case .failure: label = "failure"
        case .illegalArgument: label = "illegal_argument"
        case .invalidUIElementObserver: label = "invalid_observer"
        case .attributeUnsupported: label = "attribute_unsupported"
        case .notificationUnsupported: label = "notification_unsupported"
        case .notImplemented: label = "not_implemented"
        case .notificationAlreadyRegistered: label = "notification_already_registered"
        case .notificationNotRegistered: label = "notification_not_registered"
        case .noValue: label = "no_value"
        case .parameterizedAttributeUnsupported: label = "parameterized_attribute_unsupported"
        case .notEnoughPrecision: label = "not_enough_precision"
        @unknown default: label = "other"
        }
        diagnostics["front"] = front ? "1" : "0"
        diagnostics["menu_state"] = "enabled"
        diagnostics["ax_result"] = label
        diagnostics["ax_code"] = String(result.rawValue)
        diagnostics["ax_action"] = "AXPressMenu"
        // Even an AX success needs fresh evidence in the original window.
        return ExecOutcome(ok: result == .success, error: result == .success ? nil : "press_unverified",
                           via: "ax-press", postedAt: time, observed: diagnostics,
                           cursor: point)
    }

    struct FileRowSelection {
        let valid: (ProcessIdentity) -> Bool
    }

    // AX focus on a filename is not row selection. Bind the exact row only
    // after reading it back. Never repair a changed selection during a chord.
    func selectFileRow(_ hit: FileRowHit, at point: CGPoint, target: ProcessIdentity,
                         planned: [OSEvent]) -> ExecOutcome {
        func matches(_ executor: Executor) -> Bool {
            !executor.cancelled && (executor.mode != .drive || executor.frontmostPID() == target.pid)
                && hit.stillMatches() && executor.boundTarget() == target
                && executor.targetAlive(target) && !executor.cancelled
        }
        guard hit.pid == target.pid, hit.frame.contains(point), hit.enabled, matches(self) else {
            return ExecOutcome(ok: false, error: "stale_target", via: "none")
        }
        let start = clock.now()
        guard hit.select(), matches(self) else {
            return ExecOutcome(ok: false, error: "selection_unverified", via: "ax-value",
                               observed: ["ax_result": "selection_unverified"], cursor: point)
        }
        let proof = FileRowSelection { [weak self] current in
            guard let self, current == target, self.clock.now() - start <= 5,
                  matches(self), hit.readyForKeys() else { return false }
            return !self.cancelled
        }
        guard bindFileRowSelection(proof) else {
            return ExecOutcome(ok: false, error: "selection_unverified", via: "ax-value",
                               observed: ["ax_result": "selection_unverified"], cursor: point)
        }
        return ExecOutcome(ok: true, via: "ax-value", postedAt: start,
                           observed: ["front": frontmostPID() == target.pid ? "1" : "0", "ax_result": "selected"],
                           planned: planned, cursor: point)
    }
}
