import Foundation

// MARK: - Declarative Micro-Surface (A2UI v1 Subset — Phase 1 + Phase 2 Catalog)

public enum SurfaceOp: String, Equatable, Sendable {
    case upsert
    case patchData = "patch_data"
}

public enum SurfacePlacement: String, Equatable, Sendable {
    case island
    case cornerPill = "corner_pill"
}

public enum SurfaceLifecycle: String, Equatable, Sendable {
    case ephemeral
    case pinned
}

public enum SurfaceGap: String, Equatable, Sendable {
    case sm
    case md
}

public enum SurfaceJustify: String, Equatable, Sendable {
    case start
    case between
    case end
}

public enum SurfaceTextStyle: String, Equatable, Sendable {
    case title
    case body
    case caption
    case mono
}

public enum SurfaceBadgeTone: String, Equatable, Sendable {
    case neutral
    case info
    case success
    case warning
    case danger
}

public enum SurfaceButtonTone: String, Equatable, Sendable {
    case primary
    case secondary
    case danger
}

public enum SurfaceLocalOpKind: String, Equatable, Sendable {
    case togglePause = "toggle_pause"
    case reset
    case dismiss
}

public struct SurfaceLocalOp: Equatable, Sendable {
    public let target: String
    public let op: SurfaceLocalOpKind

    public init(target: String, op: SurfaceLocalOpKind) {
        self.target = target
        self.op = op
    }
}

public struct SurfaceActionSpec: Equatable, Sendable {
    public let name: String
    public let context: [String: JSONValue]?

    public init(name: String, context: [String: JSONValue]? = nil) {
        self.name = name
        self.context = context
    }

    public func resolvedContext(data: JSONValue?) -> JSONValue? {
        guard let context, !context.isEmpty else { return nil }
        var out: [String: JSONValue] = [:]
        for (key, value) in context {
            if case .object(let obj) = value, obj.count == 1, case .string(let path)? = obj["@path"] {
                if let resolved = JSONPointer.resolve(path, in: data) {
                    out[key] = resolved
                }
            } else {
                out[key] = value
            }
        }
        return out.isEmpty ? nil : .object(out)
    }
}

public enum SurfaceTextValue: Equatable, Sendable {
    case literal(String)
    case path(String)

    public func resolve(in data: JSONValue?) -> String {
        switch self {
        case .literal(let s):
            return s
        case .path(let p):
            guard let resolved = JSONPointer.resolve(p, in: data) else { return "" }
            switch resolved {
            case .string(let s): return s
            case .number(let d):
                return d.rounded() == d ? String(Int64(d)) : String(d)
            case .bool(let b): return b ? "true" : "false"
            default: return ""
            }
        }
    }
}

public struct SurfaceChecklistItem: Equatable, Sendable, Identifiable {
    public let id: String
    public let text: String
    public let checked: Bool

    public init(id: String, text: String, checked: Bool = false) {
        self.id = id
        self.text = text
        self.checked = checked
    }
}

public struct SurfaceKeyValueItem: Equatable, Sendable {
    public let label: String
    public let value: SurfaceTextValue
    public let copyable: Bool
    public let insertable: Bool

    public init(label: String, value: SurfaceTextValue, copyable: Bool = true, insertable: Bool = false) {
        self.label = label
        self.value = value
        self.copyable = copyable
        self.insertable = insertable
    }
}

public struct SurfaceChoiceItem: Equatable, Sendable, Identifiable {
    public let id: String
    public let title: String
    public let subtitle: String?
    public let badge: String?

    public init(id: String, title: String, subtitle: String? = nil, badge: String? = nil) {
        self.id = id
        self.title = title
        self.subtitle = subtitle
        self.badge = badge
    }
}

public enum JSONPointer {
    public static func resolve(_ path: String, in root: JSONValue?) -> JSONValue? {
        guard let root, path.hasPrefix("/") else { return nil }
        let segments = path.dropFirst().split(separator: "/", omittingEmptySubsequences: false).map {
            String($0).replacingOccurrences(of: "~1", with: "/").replacingOccurrences(of: "~0", with: "~")
        }
        var current = root
        for segment in segments {
            guard case .object(let dict) = current, let next = dict[segment] else { return nil }
            current = next
        }
        return current
    }

    /// Shallow-to-deep merge of patch object keys into an existing data model.
    public static func merge(base: JSONValue?, patch: JSONValue?) -> JSONValue? {
        guard let patch else { return base }
        guard case .object(let patchObj) = patch else { return patch }
        var merged: [String: JSONValue]
        if case .object(let baseObj) = base {
            merged = baseObj
        } else {
            merged = [:]
        }
        for (k, v) in patchObj {
            if case .object = v, let existing = merged[k], case .object = existing {
                merged[k] = merge(base: existing, patch: v)
            } else {
                merged[k] = v
            }
        }
        return .object(merged)
    }
}

public enum SurfaceNode: Equatable, Sendable {
    case column(id: String, children: [String], gap: SurfaceGap)
    case row(id: String, children: [String], gap: SurfaceGap, justify: SurfaceJustify)
    case text(id: String, text: SurfaceTextValue, style: SurfaceTextStyle)
    case badge(id: String, text: SurfaceTextValue, tone: SurfaceBadgeTone)
    case countdown(id: String, durationMs: Int?, endTs: Double?, label: String?, soundOnEnd: Bool, onFinish: SurfaceActionSpec?)
    case stopwatch(id: String, label: String?, autostart: Bool)
    case checklist(id: String, title: String?, items: [SurfaceChecklistItem])
    case keyValue(id: String, items: [SurfaceKeyValueItem])
    case choiceList(id: String, items: [SurfaceChoiceItem], action: String)
    case button(id: String, label: String, tone: SurfaceButtonTone, localOp: SurfaceLocalOp?, action: SurfaceActionSpec?)

    public var id: String {
        switch self {
        case .column(let id, _, _),
             .row(let id, _, _, _),
             .text(let id, _, _),
             .badge(let id, _, _),
             .countdown(let id, _, _, _, _, _),
             .stopwatch(let id, _, _),
             .checklist(let id, _, _),
             .keyValue(let id, _),
             .choiceList(let id, _, _),
             .button(let id, _, _, _, _):
            return id
        }
    }
}

public struct ParsedSurface: Equatable, Sendable {
    public static let maxComponents = 32
    public static let maxDepth = 8
    public static let maxPinnedSurfaces = 3
    public static let maxChecklistItems = 12
    public static let maxKeyValueItems = 12
    public static let maxChoiceItems = 8

    public let surfaceID: String
    public let placement: SurfacePlacement
    public let lifecycle: SurfaceLifecycle
    public let epoch: Int?
    public let ttlMs: Int?
    public let fallbackText: String
    public let rootID: String
    public let nodes: [String: SurfaceNode]
    public var data: JSONValue?

    public init(surfaceID: String, placement: SurfacePlacement, lifecycle: SurfaceLifecycle,
                epoch: Int?, ttlMs: Int?, fallbackText: String,
                rootID: String, nodes: [String: SurfaceNode], data: JSONValue?) {
        self.surfaceID = surfaceID
        self.placement = placement
        self.lifecycle = lifecycle
        self.epoch = epoch
        self.ttlMs = ttlMs
        self.fallbackText = fallbackText
        self.rootID = rootID
        self.nodes = nodes
        self.data = data
    }

    public static func parse(_ wire: UISurface) -> ParsedSurface? {
        guard !wire.surface_id.isEmpty,
              let op = SurfaceOp(rawValue: wire.op), op == .upsert,
              let placement = SurfacePlacement(rawValue: wire.placement),
              let lifecycle = SurfaceLifecycle(rawValue: wire.lifecycle),
              let rawComponents = wire.components,
              !rawComponents.isEmpty,
              rawComponents.count <= maxComponents
        else { return nil }

        var nodes: [String: SurfaceNode] = [:]
        var firstID: String?

        for raw in rawComponents {
            guard let node = parseNode(raw), nodes[node.id] == nil else { return nil }
            if firstID == nil { firstID = node.id }
            nodes[node.id] = node
        }

        let rootID = nodes["root"] != nil ? "root" : (firstID ?? "")
        guard !rootID.isEmpty, nodes[rootID] != nil else { return nil }

        // Validate children exist, tree is acyclic, no duplicate references, and depth <= maxDepth.
        var visiting: Set<String> = []
        var visited: Set<String> = []
        func walk(_ id: String, depth: Int) -> Bool {
            guard depth <= maxDepth, !visiting.contains(id), !visited.contains(id), let node = nodes[id] else {
                return false
            }
            visiting.insert(id)
            let children: [String]
            switch node {
            case .column(_, let c, _), .row(_, let c, _, _): children = c
            default: children = []
            }
            for child in children {
                guard walk(child, depth: depth + 1) else { return false }
            }
            visiting.remove(id)
            visited.insert(id)
            return true
        }
        guard walk(rootID, depth: 1) else { return nil }

        return ParsedSurface(
            surfaceID: wire.surface_id,
            placement: placement,
            lifecycle: lifecycle,
            epoch: wire.epoch,
            ttlMs: wire.ttl_ms,
            fallbackText: wire.fallback_text,
            rootID: rootID,
            nodes: nodes,
            data: wire.data
        )
    }

    private static func parseTextOrPath(_ value: JSONValue?) -> SurfaceTextValue? {
        guard let value else { return nil }
        if case .string(let s) = value, !s.isEmpty { return .literal(s) }
        if case .object(let obj) = value, obj.count == 1, case .string(let p)? = obj["@path"], p.hasPrefix("/") {
            return .path(p)
        }
        return nil
    }

    private static func parseAction(_ value: JSONValue?) -> SurfaceActionSpec? {
        guard case .object(let obj)? = value,
              case .string(let name)? = obj["name"], !name.isEmpty
        else { return nil }
        let context: [String: JSONValue]?
        if let rawCtx = obj["context"] {
            guard case .object(let dict) = rawCtx else { return nil }
            context = dict
        } else {
            context = nil
        }
        return SurfaceActionSpec(name: name, context: context)
    }

    private static func parseLocalOp(_ value: JSONValue?) -> SurfaceLocalOp? {
        guard case .object(let obj)? = value,
              case .string(let target)? = obj["target"], !target.isEmpty,
              case .string(let rawOp)? = obj["op"],
              let op = SurfaceLocalOpKind(rawValue: rawOp)
        else { return nil }
        return SurfaceLocalOp(target: target, op: op)
    }

    private static func parseNode(_ raw: JSONValue) -> SurfaceNode? {
        guard case .object(let obj) = raw,
              case .string(let id)? = obj["id"], !id.isEmpty,
              case .string(let type)? = obj["type"]
        else { return nil }

        switch type {
        case "Column":
            guard case .array(let rawChildren)? = obj["children"], !rawChildren.isEmpty else { return nil }
            var children: [String] = []
            for item in rawChildren {
                guard case .string(let cid) = item, !cid.isEmpty else { return nil }
                children.append(cid)
            }
            let gap = obj["gap"].flatMap { if case .string(let g) = $0 { return SurfaceGap(rawValue: g) } else { return nil } } ?? .sm
            return .column(id: id, children: children, gap: gap)

        case "Row":
            guard case .array(let rawChildren)? = obj["children"], !rawChildren.isEmpty else { return nil }
            var children: [String] = []
            for item in rawChildren {
                guard case .string(let cid) = item, !cid.isEmpty else { return nil }
                children.append(cid)
            }
            let gap = obj["gap"].flatMap { if case .string(let g) = $0 { return SurfaceGap(rawValue: g) } else { return nil } } ?? .sm
            let justify = obj["justify"].flatMap { if case .string(let j) = $0 { return SurfaceJustify(rawValue: j) } else { return nil } } ?? .start
            return .row(id: id, children: children, gap: gap, justify: justify)

        case "Text":
            guard let text = parseTextOrPath(obj["text"]) else { return nil }
            let style = obj["style"].flatMap { if case .string(let s) = $0 { return SurfaceTextStyle(rawValue: s) } else { return nil } } ?? .body
            return .text(id: id, text: text, style: style)

        case "Badge":
            guard let text = parseTextOrPath(obj["text"]) else { return nil }
            let tone = obj["tone"].flatMap { if case .string(let t) = $0 { return SurfaceBadgeTone(rawValue: t) } else { return nil } } ?? .neutral
            return .badge(id: id, text: text, tone: tone)

        case "Countdown":
            let durationMs: Int?
            if case .number(let raw)? = obj["duration_ms"], raw.rounded() == raw, raw >= 1000, raw <= 86_400_000 {
                durationMs = Int(raw)
            } else {
                durationMs = nil
            }
            let endTs: Double?
            if case .number(let t)? = obj["end_ts"], t > 0 {
                endTs = t
            } else {
                endTs = nil
            }
            guard durationMs != nil || endTs != nil else { return nil }
            let label: String? = if case .string(let s)? = obj["label"], !s.isEmpty { s } else { nil }
            let soundOnEnd: Bool = if case .bool(let b)? = obj["sound_on_end"] { b } else { true }
            let onFinish: SurfaceActionSpec? = obj["on_finish"] != nil ? parseAction(obj["on_finish"]) : nil
            if obj["on_finish"] != nil && onFinish == nil { return nil }
            return .countdown(id: id, durationMs: durationMs, endTs: endTs, label: label, soundOnEnd: soundOnEnd, onFinish: onFinish)

        case "Stopwatch":
            let label: String? = if case .string(let s)? = obj["label"], !s.isEmpty { s } else { nil }
            let autostart: Bool = if case .bool(let b)? = obj["autostart"] { b } else { true }
            return .stopwatch(id: id, label: label, autostart: autostart)

        case "Checklist":
            guard case .array(let rawItems)? = obj["items"],
                  !rawItems.isEmpty, rawItems.count <= maxChecklistItems
            else { return nil }
            let title: String? = if case .string(let s)? = obj["title"], !s.isEmpty { s } else { nil }
            var items: [SurfaceChecklistItem] = []
            var seen: Set<String> = []
            for (idx, rawItem) in rawItems.enumerated() {
                guard case .object(let entry) = rawItem,
                      case .string(let text)? = entry["text"], !text.isEmpty
                else { return nil }
                let itemID: String = if case .string(let s)? = entry["id"], !s.isEmpty { s } else { "item_\(idx + 1)" }
                guard !seen.contains(itemID) else { return nil }
                seen.insert(itemID)
                let checked: Bool = if case .bool(let b)? = entry["checked"] { b } else { false }
                items.append(SurfaceChecklistItem(id: itemID, text: text, checked: checked))
            }
            return .checklist(id: id, title: title, items: items)

        case "KeyValue":
            guard case .array(let rawItems)? = obj["items"],
                  !rawItems.isEmpty, rawItems.count <= maxKeyValueItems
            else { return nil }
            var items: [SurfaceKeyValueItem] = []
            for rawItem in rawItems {
                guard case .object(let entry) = rawItem,
                      case .string(let label)? = entry["label"], !label.isEmpty,
                      let value = parseTextOrPath(entry["value"])
                else { return nil }
                let copyable: Bool = if case .bool(let b)? = entry["copyable"] { b } else { true }
                let insertable: Bool = if case .bool(let b)? = entry["insertable"] { b } else { false }
                items.append(SurfaceKeyValueItem(label: label, value: value, copyable: copyable, insertable: insertable))
            }
            return .keyValue(id: id, items: items)

        case "ChoiceList":
            guard case .array(let rawItems)? = obj["items"],
                  !rawItems.isEmpty, rawItems.count <= maxChoiceItems,
                  case .string(let action)? = obj["action"], !action.isEmpty
            else { return nil }
            var items: [SurfaceChoiceItem] = []
            var seen: Set<String> = []
            for (idx, rawItem) in rawItems.enumerated() {
                guard case .object(let entry) = rawItem,
                      case .string(let title)? = entry["title"], !title.isEmpty
                else { return nil }
                let itemID: String = if case .string(let s)? = entry["id"], !s.isEmpty { s } else { "choice_\(idx + 1)" }
                guard !seen.contains(itemID) else { return nil }
                seen.insert(itemID)
                let subtitle: String? = if case .string(let s)? = entry["subtitle"], !s.isEmpty { s } else { nil }
                let badge: String? = if case .string(let s)? = entry["badge"], !s.isEmpty { s } else { nil }
                items.append(SurfaceChoiceItem(id: itemID, title: title, subtitle: subtitle, badge: badge))
            }
            return .choiceList(id: id, items: items, action: action)

        case "Button":
            guard case .string(let label)? = obj["label"], !label.isEmpty else { return nil }
            let tone = obj["tone"].flatMap { if case .string(let t) = $0 { return SurfaceButtonTone(rawValue: t) } else { return nil } } ?? .secondary
            let localOp = obj["local_op"] != nil ? parseLocalOp(obj["local_op"]) : nil
            let action = obj["action"] != nil ? parseAction(obj["action"]) : nil
            guard (localOp != nil) != (action != nil) else { return nil }
            return .button(id: id, label: label, tone: tone, localOp: localOp, action: action)

        default:
            return nil
        }
    }
}

// MARK: - Monotonic Countdown & Stopwatch Runtime States

public struct CountdownState: Equatable, Sendable {
    public let totalDuration: Double
    public private(set) var remaining: Double
    public private(set) var isPaused: Bool = false
    public private(set) var isFinished: Bool = false
    public private(set) var finishCallbackInvalidated: Bool = false
    private var deadline: Double?

    public init(durationSeconds: Double, now: Double) {
        let clamped = max(1.0, min(86_400.0, durationSeconds))
        self.totalDuration = clamped
        self.remaining = clamped
        self.deadline = now + clamped
    }

    public init(endTimestamp: Double, wallNow: Double, monotonicNow: Double) {
        let rem = max(0.0, endTimestamp - wallNow)
        self.totalDuration = max(1.0, rem)
        self.remaining = rem
        if rem <= 0 {
            self.isFinished = true
            self.deadline = nil
        } else {
            self.deadline = monotonicNow + rem
        }
    }

    public var progress: Double {
        guard totalDuration > 0 else { return 0 }
        return max(0, min(1, remaining / totalDuration))
    }

    public var displaySeconds: Int {
        isFinished ? 0 : Int(ceil(max(0, remaining)))
    }

    public var formattedClock: String {
        let secs = displaySeconds
        let hours = secs / 3600
        let minutes = (secs % 3600) / 60
        let seconds = secs % 60
        if hours > 0 {
            return String(format: "%d:%02d:%02d", hours, minutes, seconds)
        }
        return String(format: "%02d:%02d", minutes, seconds)
    }

    /// Advances the timer to `now`. Returns true on the single transition into finished state.
    @discardableResult
    public mutating func tick(now: Double) -> Bool {
        guard !isPaused, !isFinished, let deadline else { return false }
        let next = deadline - now
        if next <= 0 {
            remaining = 0
            isFinished = true
            self.deadline = nil
            return true
        }
        remaining = next
        return false
    }

    public mutating func togglePause(now: Double) {
        guard !isFinished else { return }
        if isPaused {
            isPaused = false
            deadline = now + remaining
        } else {
            _ = tick(now: now)
            guard !isFinished else { return }
            isPaused = true
            deadline = nil
        }
    }

    public mutating func reset(now: Double) {
        remaining = totalDuration
        isPaused = false
        isFinished = false
        deadline = now + totalDuration
    }

    public mutating func invalidateFinishCallback() {
        finishCallbackInvalidated = true
    }
}

public struct StopwatchState: Equatable, Sendable {
    public private(set) var elapsed: Double = 0
    public private(set) var isPaused: Bool
    private var startedAt: Double?

    public init(autostart: Bool = true, now: Double) {
        self.isPaused = !autostart
        self.startedAt = autostart ? now : nil
    }

    public var formattedClock: String {
        let total = max(0, Int(floor(elapsed)))
        let hours = total / 3600
        let minutes = (total % 3600) / 60
        let seconds = total % 60
        if hours > 0 {
            return String(format: "%d:%02d:%02d", hours, minutes, seconds)
        }
        return String(format: "%02d:%02d", minutes, seconds)
    }

    public mutating func tick(now: Double) {
        guard !isPaused, let startedAt else { return }
        elapsed = max(0, now - startedAt)
    }

    public mutating func togglePause(now: Double) {
        if isPaused {
            isPaused = false
            startedAt = now - elapsed
        } else {
            tick(now: now)
            isPaused = true
            startedAt = nil
        }
    }

    public mutating func reset(now: Double) {
        elapsed = 0
        startedAt = isPaused ? nil : now
    }
}
