import AppKit
import FreefallCore

/// A window can expose the same directory more than once, including a
/// covered row. Choose only within the highest-priority matching window.
struct DirectoryChoice {
    private var paths = Set<String>()
    private(set) var hasFocusedMatch = false
    private var availableMatch = false
    private(set) var options = [String]()

    var status: String {
        if paths.count > 1 { return "ambiguous" }
        if availableMatch { return "ready" }
        return paths.isEmpty ? "missing" : "blocked"
    }

    @discardableResult
    mutating func add(path: String, focused: Bool, available: Bool, label: String? = nil) -> Bool {
        if hasFocusedMatch && !focused { return false }
        if focused && !hasFocusedMatch {
            hasFocusedMatch = true
            paths.removeAll()
            options.removeAll()
            availableMatch = false
        }
        paths.insert(path)
        if available, let label, options.count < 3, !options.contains(label) { options.append(label) }
        guard available && !availableMatch else { return false }
        availableMatch = true
        return true
    }
}

/// A single-use reference to one visible row, never a new session-wide input target.
/// No directory name crosses the wire. A choice retains its original window
/// and file identity for one fresh traversal, never a point to click later.
struct DirectoryOption {
    let id = "pick_" + UUID().uuidString
    let label: String
    let url: URL
    let resource: NSObject
    let owner: ProcessIdentity
    let window: Int
    let task: String
    let created = ProcessInfo.processInfo.systemUptime
}

final class DirectorySearch: RandomAccessCollection {
    private let names: [String]
    var startIndex: Int { names.startIndex }
    var endIndex: Int { names.endIndex }
    subscript(i: Int) -> String { names[i] }
    let task: String
    let selected: DirectoryOption?
    var candidates = [DirectoryOption]()
    var offered = [DirectoryOption]()

    init(_ names: [String], task: String, selected: DirectoryOption?) {
        self.names = names
        self.task = task
        self.selected = selected
    }

    func remember(_ label: String, _ url: URL, _ owner: ProcessIdentity, _ number: Int) {
        guard selected == nil, candidates.count < 32,
              let id = ScreenDirectory.localDirectoryID(url, pid: owner.pid) else { return }
        candidates.append(DirectoryOption(label: label, url: url, resource: id, owner: owner, window: number, task: task))
    }

    func offer(_ labels: [String]) {
        guard selected == nil, !labels.isEmpty, labels.count <= 3 else { return }
        let matches = labels.map { label in candidates.filter { $0.label == label } }
        guard matches.allSatisfy({ $0.count == 1 }) else { return }
        offered = matches.compactMap(\.first)
    }
}

/// Only the hit rectangle and opaque token leave the Mac.
final class ScreenDirectory {
    let token: String
    private let originalFront: pid_t?
    private let localID: NSObject?
    let target: ProcessIdentity
    let window: AXNode
    let number: Int
    let row: ElementEntry<AXNode>
    let url: URL
    let mapping: Mapping
    let gesture: String
    let backend: Executor
    let point: CGPoint
    private var selected = false
    private var consumed = false
    private var previousWindows: [AXNode]?

    init(target: ProcessIdentity, window: AXNode, number: Int, row: ElementEntry<AXNode>, url: URL,
         mapping: Mapping, gesture: String, point: CGPoint, backend: Executor, allowLocal: Bool) {
        originalFront = Apps.frontmost?.processIdentifier
        localID = allowLocal ? Self.localDirectoryID(url, pid: target.pid) : nil
        token = (localID == nil ? "dir_" : "dir_local-") + UUID().uuidString
        self.target = target
        self.window = window
        self.number = number
        self.row = row
        self.url = url
        self.mapping = mapping
        self.gesture = gesture
        self.point = point
        self.backend = backend
    }

    static func permits(_ command: Command, mode: InputMode, gesture: String, selected: Bool) -> Bool {
        guard ["open", "double", "shortcut"].contains(gesture) else { return false }
        if mode == .guide {
            if case .pointAt = command { return true }
            return false
        }
        if gesture != "shortcut" { return Executor.isFolderGesture(command) }
        switch command {
        case .click(_, _, .left, 1): return !selected
        case .press(let keys): return selected && keys.count == 2 && Executor.chordKeys(keys) == ["cmd", "o"]
        default: return false
        }
    }

    // A third-party AX tree can describe a button as a directory. Only
    // the system file browser and real, non-package local folders qualify.
    static func localDirectoryID(_ url: URL, pid: pid_t) -> NSObject? {
        guard NSRunningApplication(processIdentifier: pid)?.bundleURL?.path == "/System/Library/CoreServices/Finder.app"
        else { return nil }
        return ordinaryDirectoryID(url)
    }

    static func ordinaryDirectoryID(_ url: URL) -> NSObject? {
        guard url.isFileURL, url.host?.isEmpty != false, url.hasDirectoryPath else { return nil }
        let fresh = URL(fileURLWithPath: url.path, isDirectory: true)
        guard let values = try? fresh.resourceValues(forKeys: [.isDirectoryKey, .isPackageKey, .isAliasFileKey,
                .isSymbolicLinkKey, .volumeIsLocalKey, .fileResourceIdentifierKey]),
              values.isDirectory == true, values.isPackage == false, values.isAliasFile == false,
              values.isSymbolicLink == false, values.volumeIsLocal == true else { return nil }
        return values.fileResourceIdentifier as? NSObject
    }

    static func documentURL(_ value: String) -> URL? {
        if value.hasPrefix("/") { return URL(fileURLWithPath: value, isDirectory: true).standardizedFileURL }
        guard let url = URL(string: value), url.isFileURL, url.host?.isEmpty != false else { return nil }
        return url.standardizedFileURL
    }

    static func document(_ window: AXNode) -> URL? {
        let attribute = window.attr(kAXDocumentAttribute)
        if let url = attribute as? URL, url.isFileURL { return url.standardizedFileURL }
        if let value = attribute as? String, let url = documentURL(value) { return url }
        return window.node(kAXProxyAttribute)?.attr(kAXURLAttribute) as? URL
    }

    static func matches(_ target: URL, document: URL?, title: String, children: [URL]) -> Bool {
        guard target.isFileURL, target.host?.isEmpty != false else { return false }
        let path = target.standardizedFileURL.path
        if let document {
            return document.isFileURL && document.host?.isEmpty != false && document.standardizedFileURL.path == path
        }
        return title == target.lastPathComponent && children.contains {
            $0.isFileURL && $0.host?.isEmpty != false && $0.deletingLastPathComponent().standardizedFileURL.path == path
        }
    }

    // Some file browsers omit AXDocument. A title or a selection alone is
    // insufficient. Require a direct child in the same window's visible list.
    static func visibleChildren(_ window: AXNode) -> [URL] {
        var queue = [window], urls: [URL] = []
        let start = ProcessInfo.processInfo.systemUptime
        while let node = queue.popLast(), urls.count < 8, ProcessInfo.processInfo.systemUptime - start < 0.3 {
            if node.role == kAXTextFieldRole {
                if !node.isSecure, let url = node.attr(kAXURLAttribute) as? URL,
                   Executor.isFileRow(url, actions: node.actions) { urls.append(url) }
            } else { queue += listChildren(node, role: node.role) }
        }
        return urls
    }

    static func listChildren(_ node: AXNode, role: String) -> [AXNode] {
        if role == kAXTableRole || role == kAXOutlineRole {
            if let rows = node.attr(kAXVisibleRowsAttribute) as? [AXUIElement], !rows.isEmpty {
                return rows.map(AXNode.init)
            }
            return node.children
        }
        return [kAXWindowRole, kAXGroupRole, kAXSplitGroupRole, kAXScrollAreaRole,
                kAXRowRole, kAXCellRole, "AXLayoutArea", "AXLayoutItem"].contains(role) ? node.children : []
    }

    static func key(_ text: String) -> String {
        text.precomposedStringWithCanonicalMapping.lowercased()
            .replacingOccurrences(of: "(?<=[一-鿿]) +(?=[a-z])|(?<=[a-z]) +(?=[一-鿿])",
                                  with: "", options: .regularExpression)
    }

    static func qualifiedMatch(_ keys: Set<String>, name: String, url: URL, title: String) -> Bool {
        keys.count > 1 && !title.isEmpty && title == url.deletingLastPathComponent().lastPathComponent &&
            name == url.lastPathComponent && keys.contains(key(title + "里的" + name))
    }

    static func soundsLike(_ a: String, _ b: String) -> Bool {
        guard a != b, a.count == b.count, (2...12).contains(a.count),
              [a, b].allSatisfy({ $0.range(of: "^[一-鿿]+$", options: .regularExpression) != nil }) else { return false }
        func latin(_ text: String) -> String? {
            text.applyingTransform(.mandarinToLatin, reverse: false)?
                .applyingTransform(.stripDiacritics, reverse: false)
        }
        guard let sound = latin(a) else { return false }
        return sound == latin(b)
    }

    // Local overlay only. Never pass visible labels to the wire, speech or input.
    static func option(name: String, url: URL, title: String) -> String? {
        let label = title + "里的" + name
        guard !title.isEmpty, title == url.deletingLastPathComponent().lastPathComponent,
              name == url.lastPathComponent, label.count <= 32,
              label.range(of: "[^一-鿿A-Za-z0-9_ -]", options: .regularExpression) == nil else { return nil }
        return label
    }

    // Two disjoint standard windows have an unambiguous spatial relationship.
    // Never infer a side from the only row whose name happens to match.
    static func sideMatches(_ side: String, _ bounds: CGRect, _ frames: [CGRect]) -> Bool {
        guard frames.count == 2, frames.contains(bounds), let other = frames.first(where: { $0 != bounds }),
              !bounds.isEmpty, !other.isEmpty else { return false }
        switch side {
        case "left": return bounds.maxX <= other.minX
        case "right": return bounds.minX >= other.maxX
        case "top": return bounds.maxY <= other.minY
        case "bottom": return bounds.minY >= other.maxY
        default: return false
        }
    }

    private var positionValid: () -> Bool = { true }

    /// Limit traversal to lists in on-screen, standard directory windows.
    /// Only hit-tested, visible rows may supply a local suggestion or input.
    static func find(_ names: DirectorySearch, gesture: String, mapping: Mapping, backend: Executor,
                     bound: ProcessIdentity?, allowLocal: Bool, hint: (String) -> Void = { _ in },
                     side: String?, appName: String?, valid: @escaping () -> Bool) -> (ScreenDirectory?, String) {
        if let appName, appName.isEmpty || appName.count > 100 || key(appName).isEmpty { return (nil, "stale") }
        guard !names.isEmpty, names.count <= 3,
              names.allSatisfy({ !$0.isEmpty && $0.count <= 255 && !$0.contains("/") }),
              ["open", "double", "shortcut"].contains(gesture),
              let windows = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements],
                                                        kCGNullWindowID) as? [[String: Any]] else { return (nil, "stale") }
        let keys = Set(names.map(key))
        let own = ProcessInfo.processInfo.processIdentifier
        let display = mapping.display
        let area = CGRect(x: display.x, y: display.y, width: display.widthPt, height: display.heightPt)
        var match: ScreenDirectory?
        var choice = DirectoryChoice()
        let qualified = keys.count > 1 && keys.contains { $0.contains("里的") }
        let spoken = allowLocal && keys.count > 1 ? keys.filter {
            $0.range(of: "^[一-鿿]{2,12}$", options: .regularExpression) != nil && !$0.hasSuffix("文件夹")
        } : []
        var similar = [String]()
        let frontPID = Apps.frontmost?.processIdentifier
        let start = ProcessInfo.processInfo.systemUptime
        for w in windows {
            guard (w[kCGWindowLayer as String] as? Int) == 0, let pid = w[kCGWindowOwnerPID as String] as? Int32,
                  pid != own, bound == nil || bound?.pid == pid, let number = w[kCGWindowNumber as String] as? Int,
                  let dict = w[kCGWindowBounds as String] as? NSDictionary,
                  let bounds = CGRect(dictionaryRepresentation: dict), bounds.intersects(area),
                  let app = NSRunningApplication(processIdentifier: pid), let identifier = app.bundleIdentifier,
                  let identity = ProcessIdentity.of(pid), bound == nil || bound == identity else { continue }
            guard valid(), ProcessInfo.processInfo.systemUptime - start < 1.8 else { return (nil, "stale") }
            if let appName {
                let bundleName = app.bundleURL?.deletingPathExtension().lastPathComponent
                guard [app.localizedName, bundleName].compactMap({ $0 }).map(key).contains(key(appName)) else { continue }
            }
            let root = AXNode.application(pid: pid)
            AXUIElementSetMessagingTimeout(root.element, 0.1)
            let candidates = root.windows.filter { $0.frame == bounds && $0.subrole == kAXStandardWindowSubrole }
            guard candidates.count == 1, let win = candidates.first else { continue }
            let focused = frontPID == pid && root.node(kAXFocusedWindowAttribute).map {
                CFEqual($0.element, win.element)
            } == true
            let title = win.title
            func inPosition() -> Bool {
                guard let side else { return true }
                let frames = root.windows.filter { $0.subrole == kAXStandardWindowSubrole }
                    .compactMap { $0.frame }.filter { $0.intersects(area) }
                return win.frame == bounds && sideMatches(side, bounds, frames)
            }
            guard inPosition() else { continue }
            var queue = [win]
            var visited = 0
            while let node = queue.popLast() {
                visited += 1
                guard visited < 4000, valid(), ProcessInfo.processInfo.systemUptime - start < 1.8 else { return (nil, "stale") }
                let role = node.role
                if role == kAXTextFieldRole {
                    guard !node.isSecure, let f = node.frame, bounds.intersects(f),
                          let pixel = mapping.toShot(f.midX, f.midY),
                          let name = node.value else { continue }
                    let exact: Bool
                    if let pick = names.selected {
                        guard allowLocal, pick.owner == identity, pick.window == number,
                              let url = node.attr(kAXURLAttribute) as? URL, url == pick.url,
                              name == url.lastPathComponent, Self.localDirectoryID(url, pid: pid) == pick.resource else { continue }
                        exact = true
                    } else { exact = keys.contains(key(name)) }
                    let possibleHint = !exact && similar.count < 24 && spoken.contains { $0.count == name.count }
                    guard exact || qualified || possibleHint,
                          let url = node.attr(kAXURLAttribute) as? URL,
                          Executor.openAction(url, name: name, actions: node.actions) != nil else { continue }
                    let matches = exact || (qualified && qualifiedMatch(keys, name: name, url: url, title: title))
                    guard matches || possibleHint else { continue }
                    let center = CGPoint(x: f.midX, y: f.midY)
                    guard let snap = ElementReader.snapshot(node), snap.enabled,
                          Executor.folderReceiver(center, target: pid) == number,
                          Executor.fileRowHit(pid: pid, point: center, expected: node, folderName: name) != nil
                    else {
                        if matches { choice.add(path: url.standardizedFileURL.path, focused: focused, available: false) }
                        continue
                    }
                    guard matches else {
                        if !similar.contains(name) { similar.append(name) }
                        if spoken.contains(where: { soundsLike($0, name) }) { names.remember(name, url, identity, number) }
                        continue
                    }
                    let label = allowLocal ? option(name: name, url: url, title: title) : nil
                    if let label { names.remember(label, url, identity, number) }
                    guard choice.add(path: url.standardizedFileURL.path, focused: focused, available: true,
                                     label: label) else { continue }
                    let info = AXElementInfo(role: role, value: name, x: pixel.x, y: pixel.y, w: 1, h: 1, n: 1)
                    let entry = ElementEntry(info: info, actionable: true, snapshot: snap, ref: node)
                    let scoped = Executor(mode: backend.mode, targetApp: identifier, poster: backend.poster, clock: backend.clock)
                    scoped.boundTarget = {
                        guard valid(), ProcessIdentity.of(pid) == identity else { return nil }
                        return identity
                    }
                    match = ScreenDirectory(target: identity, window: win, number: number, row: entry, url: url,
                                            mapping: mapping, gesture: gesture, point: center, backend: scoped, allowLocal: allowLocal)
                    match?.positionValid = inPosition
                } else { queue += listChildren(node, role: role) }
            }
            // No other window may outrank the unique frontmost focused window.
            if focused && choice.hasFocusedMatch { break }
        }
        guard valid(), frontPID == Apps.frontmost?.processIdentifier else { return (nil, "stale") }
        if choice.status == "ambiguous", choice.options.count > 1 {
            names.offer(choice.options)
            hint("可以说" + choice.options.map { "「打开" + $0 + "文件夹」" }.joined(separator: "或") + "。")
        } else if choice.status == "missing" {
            let alternatives = similar.filter { name in spoken.contains { soundsLike($0, name) } }
            if !alternatives.isEmpty {
                names.offer(alternatives)
                hint("有读音相近的文件夹「" + alternatives.prefix(3).joined(separator: "」「") + "」，请确认名称。")
            }
        }
        guard choice.status == "ready", let match else { return (nil, choice.status) }
        if backend.mode == .drive && frontPID != match.target.pid && match.localID == nil {
            return (nil, "not_front")
        }
        return (match, "ready")
    }

    var wireRow: AXElementInfo {
        var info = row.info
        info.value = nil
        return info
    }

    // A different concrete path can be a transient selection, or the wrong
    // directory. Wait for navigation, but never override it with a visual guess.
    static func readbackStatus(_ target: URL, document: URL?, title: String, children: [URL]) -> String {
        if matches(target, document: document, title: title, children: children) { return "opened" }
        if document != nil || !children.isEmpty || (!title.isEmpty && title != target.lastPathComponent) {
            return "pending"
        }
        return "missing"
    }

    static func opensInBackground(_ mode: InputMode, _ gesture: String, _ verified: Bool) -> Bool {
        mode == .background && gesture == "open" && verified
    }

    // Finder can create a new window. Never attribute an existing window
    // with the same title to this action, or search outside the shared display.
    private func newWindowOpened(_ previous: [AXNode]) -> Bool {
        let app = AXNode.application(pid: target.pid)
        AXUIElementSetMessagingTimeout(app.element, 0.1)
        guard let visible = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements],
                                                       kCGNullWindowID) as? [[String: Any]] else { return false }
        let frames: [CGRect] = visible.compactMap { info in
            guard info[kCGWindowOwnerPID as String] as? Int32 == target.pid,
                  info[kCGWindowLayer as String] as? Int == 0,
                  let bounds = info[kCGWindowBounds as String] as? NSDictionary else { return nil }
            return CGRect(dictionaryRepresentation: bounds)
        }
        for candidate in app.windows {
            guard candidate.pid == target.pid, candidate.subrole == kAXStandardWindowSubrole,
                  let rect = candidate.frame, frames.contains(rect), mapping.display.contains(rect.midX, rect.midY),
                  !previous.contains(where: { CFEqual($0.element, candidate.element) }),
                  candidate.title == url.lastPathComponent,
                  candidate.attr(kAXMinimizedAttribute) as? Bool == false else { continue }
            let doc = Self.document(candidate)
            if Self.matches(url, document: doc, title: candidate.title,
                            children: doc == nil ? Self.visibleChildren(candidate) : []) { return true }
        }
        return false
    }

    func readback() -> String {
        guard backend.boundTarget() == target, let rect = window.frame,
              let info = CGWindowListCopyWindowInfo(.optionIncludingWindow, CGWindowID(number)) as? [[String: Any]],
              let w = info.first, w[kCGWindowOwnerPID as String] as? Int32 == target.pid,
              let bounds = w[kCGWindowBounds as String] as? NSDictionary,
              CGRect(dictionaryRepresentation: bounds) == rect, w[kCGWindowIsOnscreen as String] as? Bool == true
        else { return "stale" }
        guard sameDirectory() else { return "stale" }
        if let previousWindows, newWindowOpened(previousWindows) { return "opened" }
        let doc = Self.document(window)
        let title = window.title
        let children = doc == nil && title == url.lastPathComponent ? Self.visibleChildren(window) : []
        return Self.readbackStatus(url, document: doc, title: title, children: children)
    }

    static func ensureFront(mode: InputMode, isFront: () -> Bool, valid: () -> Bool, activate: () -> Bool) -> Bool {
        guard mode == .drive else { return true }
        guard valid() else { return false }
        if isFront() { return true }
        // A focus-change notification can win the race with activate/AXRaise.
        // Their return values are not proof; only the actual focused window is.
        guard activate() else { return valid() && isFront() }
        let deadline = ProcessInfo.processInfo.systemUptime + 0.45
        while valid() {
            if isFront() { return true }
            if ProcessInfo.processInfo.systemUptime >= deadline { break }
            Thread.sleep(forTimeInterval: 0.01)
        }
        return false
    }

    private func focusForDrive() -> Bool {
        Self.ensureFront(mode: backend.mode, isFront: {
            guard Apps.frontmost?.processIdentifier == target.pid,
                  let active = AXNode.application(pid: target.pid).node(kAXFocusedWindowAttribute) else { return false }
            return CFEqual(active.element, window.element)
        }, valid: {
            !backend.cancelled && backend.boundTarget() == target && FolderMenu.modifiersClear()
                && backend.activePreDispatchCheck?() == nil
        }, activate: {
            guard localID != nil, let originalFront, Apps.frontmost?.processIdentifier == originalFront,
                  let app = NSRunningApplication(processIdentifier: target.pid),
                  !backend.cancelled, backend.boundTarget() == target,
                  backend.activePreDispatchCheck?() == nil else { return false }
            _ = app.activate(options: [])
            guard !backend.cancelled, backend.boundTarget() == target,
                  backend.activePreDispatchCheck?() == nil else { return false }
            _ = window.perform(kAXRaiseAction)
            return true
        })
    }

    private func sameDirectory() -> Bool {
        guard let localID else { return true }
        guard let current = Self.localDirectoryID(url, pid: target.pid) else { return false }
        return localID.isEqual(current)
    }

    /// Called on the serial input queue. A failed or unknown open is never retried.
    func perform(_ command: Command, preDispatchCheck: @escaping () -> String?) -> ExecOutcome {
        let outerCheck = backend.activePreDispatchCheck
        backend.activePreDispatchCheck = preDispatchCheck
        defer { backend.activePreDispatchCheck = outerCheck }
        let refused = ExecOutcome(ok: false, error: "stale_target", via: "none")
        guard !consumed, positionValid(), Self.permits(command, mode: backend.mode, gesture: gesture, selected: selected),
              backend.boundTarget() == target, Executor.folderReceiver(point, target: target.pid) == number,
              row.ref.attr(kAXURLAttribute) as? URL == url, let hit = Executor.boundFolderHit(row, pid: target.pid, point: point),
              let current = row.ref.node(kAXWindowAttribute), CFEqual(current.element, window.element),
              sameDirectory(), !backend.cancelled else { return refused }
        if let p = command.point {
            let xy = mapping.toGlobal(Double(p.x), Double(p.y))
            guard hit.frame.contains(CGPoint(x: xy.x, y: xy.y)) else { return refused }
        }
        // Activation is an action, never part of the lookup. Recheck the
        // original receiver and row after changing focus; do not click to focus.
        guard (backend.mode != .background || FolderMenu.modifiersClear()),
              focusForDrive(), !backend.cancelled, backend.boundTarget() == target, sameDirectory(),
              Executor.folderReceiver(point, target: target.pid) == number, hit.stillMatches() else { return refused }
        consumed = true
        if gesture == "shortcut", !selected, backend.mode != .guide {
            let outcome = backend.mode == .dryRun ? backend.execute(command, mapping: mapping)
                : backend.selectFileRow(hit, at: point, target: target, planned: [])
            selected = outcome.ok
            consumed = !selected
            return outcome
        }
        if Self.opensInBackground(backend.mode, gesture, localID != nil), Executor.isFolderGesture(command) {
            let app = AXNode.application(pid: target.pid)
            AXUIElementSetMessagingTimeout(app.element, 0.1)
            let previous = app.windows
            guard previous.contains(where: { CFEqual($0.element, window.element) }),
                  backend.boundTarget() == target, !backend.cancelled, hit.stillMatches(),
                  sameDirectory(), !backend.cancelled else { return refused }
            previousWindows = previous
            if let veto = preDispatchCheck() { return ExecOutcome(ok: false, error: veto, via: "none") }
            let sent = backend.clock.now()
            let error = backend.performOpen(.folder(path: url.path), false)
            return ExecOutcome(ok: error == nil, error: error, via: "workspace", postedAt: sent)
        }
        let native = backend.mode == .drive
        return backend.execute(command, mapping: mapping, folder: native && Executor.isFolderGesture(command) ? row : nil)
    }
}
