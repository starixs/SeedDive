import AppKit
import FreefallCore

/// A single visible surface, never an application-wide enumeration on the wire.
struct VisibleControls {
    typealias Entry = ElementEntry<AXNode>
    let entries: [Entry]
    let token = "ui_" + UUID().uuidString
    let created = ProcessInfo.processInfo.systemUptime

    static func question(_ text: String, _ rows: [AXElementInfo]) -> String? {
        guard text.hasPrefix("请选择目标 ") else { return nil }
        let parts = text.split(separator: " ").dropFirst()
        let items = parts.compactMap { part -> AXElementInfo? in
            guard part.first == "#", let index = Int(part.dropFirst()) else { return nil }
            return rows.first { $0.n == index }
        }
        guard items.count == parts.count, (1...3).contains(items.count) else { return nil }
        if items.count == 1 { return "你指的是「\(items[0].title ?? "")」吗？" }
        let horizontal = Set(items.map(\.x)).count == items.count
        let order = items.map { horizontal ? $0.x : $0.y }.sorted()
        let names = items.enumerated().map { i, item -> String in
            let v = horizontal ? item.x : item.y
            let position = v == order.first ? (horizontal ? "左" : "上") : v == order.last ? (horizontal ? "右" : "下") : "中"
            return "\(i + 1). \(position)「\(item.title ?? "")」"
        }
        return "你指的是哪个？" + names.joined(separator: "  ")
    }

    static func label(_ item: AXElementInfo) -> AXElementInfo? {
        guard ["AXButton", "AXLink", "AXTab", "AXDisclosureTriangle", "AXSearchField", "AXTextField", "AXTextArea",
               "AXMenuButton", "AXPopUpButton"].contains(item.role),
              item.enabled != false, item.dialog == nil, item.layer == nil,
              let name = [item.title, item.label, item.placeholder, item.help].compactMap({ $0 })
                .first(where: { !$0.isEmpty && $0.count <= 100 && !$0.contains(where: \.isNewline) }) else { return nil }
        var info = AXElementInfo(role: item.role, title: name, label: item.label, placeholder: item.placeholder,
                                 x: item.x, y: item.y, w: item.w, h: item.h, n: item.n, help: item.help)
        info.can_type = item.can_type
        return info
    }

    static func visible(_ ref: AXNode, _ snapshot: ElementSnapshot) -> Bool {
        guard let c = snapshot.center, !ref.isSecure,
              var hit = AXNode.systemWide.element(at: CGPoint(x: c.x, y: c.y)) else { return false }
        for _ in 0..<4 {
            guard hit.pid == snapshot.pid else { return false }
            if CFEqual(hit.element, ref.element) { return true }
            guard !hit.isPressable, !hit.isText, let parent = hit.parent else { return false }
            hit = parent
        }
        return false
    }

    static func read(_ app: NSRunningApplication?, mapping: Mapping, previous: VisibleControls?) -> VisibleControls? {
        guard let app, app.processIdentifier != ProcessInfo.processInfo.processIdentifier else { return nil }
        let start = ProcessInfo.processInfo.systemUptime
        let (rows, truncated) = ElementReader.table(of: app, mapping: mapping)
        guard !truncated else { return nil }
        var entries = [Entry]()
        for var row in rows {
            guard ProcessInfo.processInfo.systemUptime - start < 0.32 else { return nil }
            guard let label = label(row.info), visible(row.ref, row.snapshot) else { continue }
            let prior = previous?.entries.first {
                CFEqual($0.ref.element, row.ref.element) && $0.snapshot.rowID == row.snapshot.rowID
                    && $0.snapshot.name == row.snapshot.name && $0.snapshot.role == row.snapshot.role
            }
            let identifier = row.info.id ?? ""
            guard identifier.utf8.count <= 140 else { return nil }
            row.info = label
            row.info.id = prior?.info.id ?? (UUID().uuidString + "|" + identifier)
            entries.append(row)
        }
        return entries.isEmpty ? nil : VisibleControls(entries: entries)
    }
}
