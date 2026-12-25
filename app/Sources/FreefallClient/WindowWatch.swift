import AppKit
import CoreGraphics
import Foundation
import FreefallCore

/// Objective evidence for close-type actions: an on-screen normal-window
/// (layer 0) list diff taken by the app, which owns Screen Recording.
/// It never infers intent beyond the chord or the traffic-light corner.
enum WindowWatch {
    struct Snapshot: Sendable {
        /// "pid:number" -> "title|x,y,wxh" at capture time.
        var entries: [String: String]
    }

    /// Seconds to watch when this command is expected to close a window, or nil.
    static func intent(_ cmd: Command, cursor: CGPoint?, own: pid_t) -> TimeInterval? {
        if case .press(let keys) = cmd {
            let chord = Executor.chordKeys(keys)
            if chord == ["cmd", "q"] || chord == ["cmd", "w"] { return 1.2 }
            if chord == ["cmd", "shift", "w"] || chord == ["cmd", "option", "w"] { return 0.9 }
        }
        if case .click(_, _, .left, 1) = cmd, let p = cursor, trafficLight(p, own: own) { return 0.6 }
        if case .double = cmd, let p = cursor, trafficLight(p, own: own) { return 0.6 }
        return nil
    }

    /// Inside the red/yellow/green zone at the top-left of the frontmost
    /// layer-0 window under the point.
    private static func trafficLight(_ p: CGPoint, own: pid_t) -> Bool {
        guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return false
        }
        for w in info {
            guard let layer = w[kCGWindowLayer as String] as? Int, layer == 0,
                  let pid = w[kCGWindowOwnerPID as String] as? pid_t, pid != own,
                  let b = w[kCGWindowBounds as String] as? [String: CGFloat] else { continue }
            let r = CGRect(x: b["X"] ?? 0, y: b["Y"] ?? 0, width: b["Width"] ?? 0, height: b["Height"] ?? 0)
            guard r.contains(p) else { continue }
            let dx = p.x - r.minX, dy = p.y - r.minY
            return dx >= 0 && dx <= 84 && dy >= 0 && dy <= 48
        }
        return false
    }

    static func snapshot(excluding own: pid_t) -> Snapshot {
        var entries: [String: String] = [:]
        guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return Snapshot(entries: entries)
        }
        for w in info {
            guard let layer = w[kCGWindowLayer as String] as? Int, layer == 0,
                  let pid = w[kCGWindowOwnerPID as String] as? pid_t, pid != own,
                  let num = w[kCGWindowNumber as String] as? NSNumber,
                  let b = w[kCGWindowBounds as String] as? [String: CGFloat] else { continue }
            if let a = (w[kCGWindowAlpha as String] as? NSNumber)?.doubleValue, a <= 0 { continue }
            let width = b["Width"] ?? 0, height = b["Height"] ?? 0
            if width < 40 || height < 40 { continue }
            let title = (w[kCGWindowName as String] as? String) ?? ""
            entries["\(pid):\(num.intValue)"] =
                "\(title)|\(Int(b["X"] ?? 0)),\(Int(b["Y"] ?? 0)),\(Int(width))x\(Int(height))"
        }
        return Snapshot(entries: entries)
    }

    /// Poll briefly on the caller's background queue. `closed`: a window that
    /// existed before is gone and did not come straight back; `changed`: the
    /// set, a title or bounds differ; `unchanged`: identical.
    static func verdict(before: Snapshot, excluding own: pid_t, wait: TimeInterval) -> String {
        let deadline = Date().addingTimeInterval(wait)
        while true {
            let now = snapshot(excluding: own)
            if !Set(before.entries.keys).isSubset(of: Set(now.entries.keys)) {
                usleep(120_000)
                let after = snapshot(excluding: own)
                if !Set(before.entries.keys).isSubset(of: Set(after.entries.keys)) { return "closed" }
            }
            if Date() >= deadline { break }
            usleep(70_000)
        }
        let now = snapshot(excluding: own)
        if !Set(before.entries.keys).isSubset(of: Set(now.entries.keys)) { return "closed" }
        return now.entries == before.entries ? "unchanged" : "changed"
    }
}
