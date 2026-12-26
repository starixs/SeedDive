import CoreGraphics
import Foundation

/// Cheap change detection for screen frames: a dense 256 x 160 sample
/// grid per frame (one point every ~5 px of a 1280 px frame); a frame counts
/// as changed when any point moves by more than `threshold`. Returns the
/// changed region in frame pixels. Pure, unit tested.
///
/// The grid used to be 32 x 20 with four points per cell, which missed small
/// changes such as a few typed characters or a label update. ScreenCaptureKit
/// then stops delivering frames for the idle screen, so the brain planned and
/// verified on a frame from before the action until something else moved.
public struct FrameGate {
    public static let cols = 256, rows = 160
    public var threshold: Int
    public private(set) var last: [UInt8]?

    public init(threshold: Int = 6) { self.threshold = threshold }

    /// Sample a luma grid from 32-bit BGRA (or RGBA) pixels.
    public static func grid(bytes: UnsafeRawPointer, width: Int, height: Int, bytesPerRow: Int) -> [UInt8] {
        grid(bytes: bytes, width: width, height: height, bytesPerRow: bytesPerRow, color: false)
    }

    // Color planes share cell centers. A status light can switch from red to
    // green with no change in luma. The alpha byte carries no screen content.
    static func grid(bytes: UnsafeRawPointer, width: Int, height: Int, bytesPerRow: Int, color: Bool) -> [UInt8] {
        let cells = cols * rows
        var out = [UInt8](repeating: 0, count: color ? 3 * cells : cells)
        let p = bytes.assumingMemoryBound(to: UInt8.self)
        // Sample at cell centers so a cell's point is not always its first pixel.
        let xs = (0..<cols).map { min(width - 1, ($0 * width + width / 2) / cols) * 4 }
        for r in 0..<rows {
            let row = p + min(height - 1, (r * height + height / 2) / rows) * bytesPerRow
            for c in 0..<cols {
                let o = xs[c]
                let i = r * cols + c
                if color {
                    out[i] = row[o]
                    out[i + cells] = row[o + 1]
                    out[i + 2 * cells] = row[o + 2]
                } else {
                    out[i] = UInt8((Int(row[o]) * 29 + Int(row[o + 1]) * 150 + Int(row[o + 2]) * 77) >> 8)
                }
            }
        }
        return out
    }

    /// Compare `grid` against `last` without advancing the baseline.
    /// Returns nil when unchanged, else `[x, y, w, h]` in frame pixels.
    public func diff(_ grid: [UInt8], width: Int, height: Int) -> [Int]? {
        guard let prev = last, prev.count == grid.count else {
            return [0, 0, width, height]
        }
        var minC = Int.max, minR = Int.max, maxC = -1, maxR = -1
        let limit = threshold
        let cols = Self.cols, rows = Self.rows
        grid.withUnsafeBufferPointer { curBuf in
            prev.withUnsafeBufferPointer { prevBuf in
                guard let cur = curBuf.baseAddress, let old = prevBuf.baseAddress else { return }
                // The bounding box only needs each row's outermost changes.
                // Color planes repeat the same row coordinates.
                for start in stride(from: 0, to: grid.count, by: cols) {
                    let count = min(cols, grid.count - start)
                    let a = cur + start, b = old + start
                    if limit >= 0 && memcmp(a, b, count) == 0 { continue }
                    var first = 0
                    while first < count && abs(Int(a[first]) - Int(b[first])) <= limit { first += 1 }
                    if first == count { continue }
                    var last = count - 1
                    while last > first && abs(Int(a[last]) - Int(b[last])) <= limit { last -= 1 }
                    let r = (start / cols) % rows
                    minC = min(minC, first)
                    maxC = max(maxC, last)
                    minR = min(minR, r)
                    maxR = max(maxR, r)
                    if minR == 0 && maxR == rows - 1 && minC == 0 && maxC == cols - 1 { break }
                }
            }
        }
        guard maxC >= 0 else { return nil }
        let cw = Double(width) / Double(cols), rh = Double(height) / Double(rows)
        let x = Int(Double(minC) * cw), y = Int(Double(minR) * rh)
        return [x, y, Int(Double(maxC + 1) * cw) - x, Int(Double(maxR + 1) * rh) - y]
    }

    /// Commit `grid` as the receiver's baseline after a frame is sent.
    public mutating func commit(_ grid: [UInt8]) {
        last = grid
    }

    /// Feed a grid; returns nil when unchanged, else the changed rect
    /// `[x, y, w, h]` in a `width` x `height` frame.
    public mutating func feed(_ grid: [UInt8], width: Int, height: Int) -> [Int]? {
        guard let rect = diff(grid, width: width, height: height) else { return nil }
        // Keep the baseline until a change is reported so successive small
        // updates can accumulate instead of disappearing into heartbeats.
        commit(grid)
        return rect
    }

    public mutating func reset() { last = nil }
}

/// Pure pacing state machine for Skydive 30 fps local sampling.
/// Inspects every sampled frame cheaply and decides whether to encode/send now,
/// record a trailing recapture intent until `minInterval` elapses, or skip.
public struct FramePacer: Sendable {
    public enum Decision: Equatable, Sendable {
        /// Encode and send this frame immediately.
        case sendNow
        /// Record a recapture intent and schedule a trailing recapture after `delay` seconds.
        case deferUntil(delay: Double)
        /// Do not encode; optionally clear a superseded pending intent.
        case skip(clearPending: Bool)
    }

    private struct Boundary: Sendable {
        var after: Double?

        func satisfied(by time: Double?) -> Bool {
            guard let after else { return true }
            guard let time else { return false }
            // The receiver also requires captured > posted on this clock.
            return time > after
        }
    }

    public var minInterval: Double
    private var changeBoundary: Boundary?
    private var actionBoundary: Boundary?
    public private(set) var hasPending = false
    public var hasActionBoundary: Bool { actionBoundary != nil }

    public func actionBoundarySatisfied(by time: Double?) -> Bool {
        actionBoundary?.satisfied(by: time) == true
    }

    public init(minInterval: Double) {
        self.minInterval = max(0, minInterval)
    }

    /// Record an action or voice/user boundary. Returns true when an already
    /// pending changed intent satisfies the boundary and should flush now.
    public mutating func noteBoundary(after: Double? = nil, allowUnchanged: Bool = false,
                                      pendingCaptured: Double? = nil) -> Bool {
        let incoming = Boundary(after: after)
        // A pending recapture is not a delivered frame. Its change may
        // disappear before the snapshot, but we still owe the action a frame.
        if allowUnchanged {
            actionBoundary = Boundary(after: Self.later(actionBoundary?.after, after))
        }
        if hasPending, incoming.satisfied(by: pendingCaptured) {
            if changeBoundary?.satisfied(by: pendingCaptured) == true { changeBoundary = nil }
            return true
        }
        if !allowUnchanged {
            changeBoundary = Boundary(after: Self.later(changeBoundary?.after, after))
        }
        return false
    }

    /// Decide what to do with a freshly sampled frame at session time `now`.
    public mutating func onSample(changed: Bool, now: Double, lastSent: Double,
                                  lastAttempt: Double = -1, heartbeat: Double,
                                  captured: Double?, afterHold: Bool) -> Decision {
        if afterHold {
            changeBoundary = nil
            actionBoundary = nil
            hasPending = false
            return .sendNow
        }
        let hitAction = actionBoundary?.satisfied(by: captured) == true
        let hitChange = changed && (changeBoundary?.satisfied(by: captured) == true)
        if hitAction || hitChange {
            clearSatisfiedBoundaries(by: captured)
            hasPending = false
            return .sendNow
        }
        let sentElapsed = lastSent < 0 ? Double.infinity : max(0, now - lastSent)
        let recentAttempt = max(lastSent, lastAttempt)
        let paceElapsed = recentAttempt < 0 ? Double.infinity : max(0, now - recentAttempt)
        if changed {
            if paceElapsed >= minInterval {
                clearSatisfiedBoundaries(by: captured)
                hasPending = false
                return .sendNow
            }
            hasPending = true
            return .deferUntil(delay: max(0.001, minInterval - paceElapsed))
        }
        if sentElapsed >= heartbeat && paceElapsed >= minInterval {
            clearSatisfiedBoundaries(by: captured)
            hasPending = false
            return .sendNow
        }
        let clear = hasPending
        hasPending = false
        return .skip(clearPending: clear)
    }

    /// Clear any armed boundary already satisfied by a frame sent via a direct flush.
    public mutating func noteSent(captured: Double?) {
        clearSatisfiedBoundaries(by: captured)
        hasPending = false
    }

    private mutating func clearSatisfiedBoundaries(by captured: Double?) {
        if actionBoundary?.satisfied(by: captured) == true { actionBoundary = nil }
        if changeBoundary?.satisfied(by: captured) == true { changeBoundary = nil }
    }

    /// Consume an armed post-action boundary when an idle callback proves the
    /// screen is unchanged after `after`.
    public mutating func consumeIdleBoundary(now: Double, captured: Double?) -> Bool {
        guard let b = actionBoundary, b.satisfied(by: captured) else { return false }
        clearSatisfiedBoundaries(by: captured)
        return true
    }

    public mutating func clearPending() { hasPending = false }

    public mutating func reset() {
        changeBoundary = nil
        actionBoundary = nil
        hasPending = false
    }

    private static func later(_ a: Double?, _ b: Double?) -> Double? {
        switch (a, b) {
        case (nil, let x), (let x, nil): return x
        case (let x?, let y?): return max(x, y)
        }
    }
}
