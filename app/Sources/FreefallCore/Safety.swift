import Foundation

/// Monotonic session clock in seconds; starts at 0 on `session.create`.
/// Single monotonic time source shared by ScreenCaptureKit `displayTime`,
/// `CGEvent.timestamp` physical takeover events, `Executor`, and `FinalReviewGate`.
public final class SessionClock: @unchecked Sendable {
    private let start: UInt64
    private let uptimeProvider: @Sendable () -> UInt64

    public init() {
        let provider: @Sendable () -> UInt64 = { DispatchTime.now().uptimeNanoseconds }
        self.uptimeProvider = provider
        self.start = provider()
    }

    public init(startNanos: UInt64) {
        self.uptimeProvider = { DispatchTime.now().uptimeNanoseconds }
        self.start = startNanos
    }

    /// Deterministic clock initializer for zero-drift cross-component tests.
    public init(startNanos: UInt64? = nil, uptimeNanos: @escaping @Sendable () -> UInt64) {
        self.uptimeProvider = uptimeNanos
        self.start = startNanos ?? uptimeNanos()
    }

    public var startUptimeNanos: UInt64 { start }

    public func now() -> Double {
        let current = uptimeProvider()
        return current >= start ? Double(current - start) / 1e9 : 0.0
    }

    public func ms(since t: Double) -> Double { (now() - t) * 1000 }

    /// Exact 128-bit conversion from `mach_absolute_time` host ticks to uptime
    /// nanoseconds, avoiding `Double` precision loss on long uptimes.
    public static func hostTicksToUptimeNanos(_ hostTicks: UInt64, numer: UInt32, denom: UInt32) -> UInt64? {
        guard denom != 0 else { return nil }
        let product = hostTicks.multipliedFullWidth(by: UInt64(numer))
        let divisor = UInt64(denom)
        // Guard against quotient overflow before dividingFullWidth.
        guard product.high < divisor else { return nil }
        let (quotient, remainder) = divisor.dividingFullWidth(product)
        // Round to nearest nanosecond without overflow.
        let roundUp = remainder >= (divisor - remainder)
        if roundUp {
            let (rounded, overflow) = quotient.addingReportingOverflow(1)
            return overflow ? quotient : rounded
        }
        return quotient
    }

    private static let cachedTimebase: (numer: UInt32, denom: UInt32)? = {
        var tb = mach_timebase_info_data_t()
        guard mach_timebase_info(&tb) == 0, tb.denom != 0 else { return nil }
        return (tb.numer, tb.denom)
    }()

    /// A host-time instant (mach_absolute_time ticks, as ScreenCaptureKit's
    /// displayTime) on this clock; nil before the clock started.
    public func at(hostTicks: UInt64) -> Double? {
        guard let tb = Self.cachedTimebase else { return nil }
        guard let nanos = Self.hostTicksToUptimeNanos(hostTicks, numer: tb.numer, denom: tb.denom) else {
            return nil
        }
        return at(uptimeNanos: nanos)
    }

    /// An uptime instant in nanoseconds (DispatchTime / CGEvent.timestamp) on this clock;
    /// nil before the clock started.
    public func at(uptimeNanos: UInt64) -> Double? {
        uptimeNanos >= start ? Double(uptimeNanos - start) / 1e9 : nil
    }

    /// Resolve a `CGEvent.timestamp` (monotonic uptime nanoseconds) onto this session clock.
    /// Synthetic events (`eventTimestampNanos == 0`) fall back to `now()`. Hardware events
    /// that predate session start clamp to `0.0`, and valid events clamp to `<= now()` so
    /// delivery jitter never places an interrupt in the future.
    public func resolveEventTime(eventTimestampNanos: UInt64) -> Double {
        let current = now()
        guard eventTimestampNanos > 0 else { return current }
        guard let resolved = at(uptimeNanos: eventTimestampNanos) else { return 0.0 }
        return min(resolved, current)
    }
}

/// Esc twice within `window` seconds stops everything. Pure logic.
public struct KillSwitch: Sendable {
    public var window: Double
    public private(set) var lastEscape: Double?
    public private(set) var reason: String?
    public var stopped: Bool { reason != nil }

    public init(window: Double = 1.0) { self.window = window }

    /// Feed an Esc key-down at time `t` (seconds). True if this one triggers the stop.
    public mutating func onEscape(at t: Double) -> Bool {
        if let last = lastEscape, t - last >= 0, t - last <= window {
            trigger("Esc pressed twice")
            lastEscape = nil
            return true
        }
        lastEscape = t
        return false
    }

    public mutating func trigger(_ why: String) { if reason == nil { reason = why } }
    public mutating func reset() {
        reason = nil
        lastEscape = nil
    }
}

/// What the listen-only tap saw, reduced to what the arbiter needs.
public struct ObservedInput: Equatable, Sendable {
    public enum Kind: String, Sendable { case keyDown, keyUp, flagsChanged, mouseDown, mouseUp, mouseMove, mouseDrag, scroll }
    public var kind: Kind
    public var keyCode: UInt16?
    /// kCGEventSourceUserData of the event; StarDive tags its own events.
    public var userData: Int64
    public var time: Double
    /// Pointer location (Quartz global points) for mouse events, when known.
    public var x: Double?
    public var y: Double?
    /// Modifier state after a `flagsChanged` event (device-independent
    /// modifier bits of its CGEventFlags), when known.
    public var flags: UInt64?
    /// Raw hardware `CGEventFlags.rawValue` (including device L/R Shift bits)
    /// for `keyDown` and `flagsChanged`, when known.
    public var rawFlags: UInt64?

    public init(kind: Kind, keyCode: UInt16? = nil, userData: Int64 = 0, time: Double, x: Double? = nil, y: Double? = nil,
                flags: UInt64? = nil, rawFlags: UInt64? = nil) {
        self.kind = kind
        self.keyCode = keyCode
        self.userData = userData
        self.time = time
        self.x = x
        self.y = y
        self.flags = flags
        self.rawFlags = rawFlags
    }

    public var isOurs: Bool { userData == StarDive.eventTag }
}

/// Decides what user input means for a running agent (user priority rules).
///
/// - Agent-tagged events are ignored.
/// - Esc twice within 1 s: `.killAll` (NACK scope "escape").
/// - Any other user key or mouse button/scroll while commands are in flight:
///   `.interrupt` (NACK scope "user-input").
/// - A `flagsChanged` event whose modifier state equals the last known one
///   changes nothing and is ignored. Keyboard remappers such as
///   Karabiner-Elements post such untagged events when the frontmost app
///   changes (#371). A real modifier press or release changes the state and
///   interrupts like any other key.
/// - Plain mouse motion interrupts only past `moveThreshold` events inside
///   `moveWindow` seconds, so a bumped trackpad does not stop a task, and,
///   when `minTravel` is above 0, only once that motion covers `minTravel`
///   points in a straight line (the pointer tolerance, `PointerTolerance`).
public struct InputArbiter: Sendable {
    public enum Decision: Equatable, Sendable { case ignore, interrupt, killAll }

    public var killSwitch = KillSwitch()
    public var moveThreshold = 3
    public var moveWindow = 0.25
    /// Straight-line travel (points) from the oldest motion event inside the
    /// window to the newest one before motion counts; 0 = any distance.
    /// Without locations on the events the count alone decides.
    public var minTravel = 0.0
    private var moves: [(time: Double, x: Double?, y: Double?)] = []
    public private(set) var lastUserInput: Double?
    /// Modifier state from the last untagged `flagsChanged` event that
    /// carried one; nothing held at start.
    public private(set) var lastFlags: UInt64 = 0

    public init() {}

    public init(tolerance: PointerTolerance) {
        apply(tolerance)
    }

    /// Use the motion rule of `t`. `.standard` is the rule above with its
    /// defaults (3 events in 0.25 s, any distance).
    public mutating func apply(_ t: PointerTolerance) {
        moveThreshold = t.moveThreshold
        moveWindow = t.moveWindow
        minTravel = t.minTravel
        moves.removeAll()
    }

    public mutating func observe(_ e: ObservedInput, agentBusy: Bool) -> Decision {
        if e.isOurs { return .ignore }
        if e.kind == .flagsChanged, let f = e.flags {
            let unchanged = f == lastFlags
            lastFlags = f
            if unchanged { return .ignore }
        }
        if e.kind == .keyDown, e.keyCode == Keys.escapeKeyCode {
            lastUserInput = e.time
            if killSwitch.onEscape(at: e.time) { return .killAll }
            return agentBusy ? .interrupt : .ignore
        }
        lastUserInput = e.time
        guard agentBusy else { return .ignore }
        switch e.kind {
        case .keyDown, .mouseDown, .scroll, .mouseDrag, .flagsChanged:
            return .interrupt
        case .mouseMove:
            moves = moves.filter { e.time - $0.time <= moveWindow } + [(e.time, e.x, e.y)]
            guard moves.count >= moveThreshold else { return .ignore }
            guard minTravel > 0, let a = moves.first, let ax = a.x, let ay = a.y, let bx = e.x, let by = e.y else {
                return .interrupt
            }
            return hypot(bx - ax, by - ay) >= minTravel ? .interrupt : .ignore
        case .keyUp, .mouseUp:
            return .ignore
        }
    }

    public func idleFor(now: Double) -> Double { lastUserInput.map { now - $0 } ?? .infinity }
}

/// How much pointer motion counts as "you took control" (Settings > Safety).
/// Gamepad and assistive pointers (head pointers, joysticks, eye trackers)
/// drift and jitter by themselves, which Standard can read as a takeover.
///
/// - `standard` (default): 3 motion events within 0.25 s, any distance:
///   exactly the rule before this setting existed.
/// - `sensitive`: 2 motion events within 0.25 s.
/// - `assistive`: 3 motion events within 0.5 s that also travel at least
///   48 points in a straight line, so drift and jitter in place never stop a
///   task while a deliberate move (about 100 points a second or faster) does.
///
/// Only motion changes: a click, key, scroll or drag by the user interrupts
/// in every tolerance, and Esc twice always stops everything. Drive and
/// Dry-run use the chosen tolerance; Background keeps Standard
/// (`effective(for:)`).
public enum PointerTolerance: String, CaseIterable, Codable, Sendable {
    case sensitive, standard, assistive

    public var moveThreshold: Int { self == .sensitive ? 2 : 3 }
    public var moveWindow: Double { self == .assistive ? 0.5 : 0.25 }
    public var minTravel: Double { self == .assistive ? 48 : 0 }

    public var title: String {
        switch self {
        case .sensitive: return "Sensitive"
        case .standard: return "Standard"
        case .assistive: return "Assistive"
        }
    }

    public var note: String {
        switch self {
        case .sensitive: return "The smallest pointer move stops a task."
        case .standard: return "A short pointer move stops a task."
        case .assistive: return "For gamepad, head and other assistive pointers: drift is ignored, a deliberate move still stops a task."
        }
    }

    /// The tolerance takeover detection uses in `mode`: the chosen one in
    /// Drive and Dry-run, Standard in Background.
    public func effective(for mode: InputMode) -> PointerTolerance {
        mode == .background ? .standard : self
    }
}

/// Downsampled luma samples for local target-patch freshness checks.
/// Retained only in client memory (never logged or sent over the wire).
public struct FrameLumaGrid: Equatable, Sendable {
    public let cols: Int
    public let rows: Int
    public let width: Int
    public let height: Int
    public let samples: [UInt8]
    /// Low-pass samples on the same lattice, for comparison across capture scales.
    public let filtered: [UInt8]?

    public init(cols: Int, rows: Int, width: Int, height: Int, samples: [UInt8], filtered: [UInt8]? = nil) {
        self.cols = cols
        self.rows = rows
        self.width = width
        self.height = height
        self.samples = samples
        self.filtered = filtered
    }

    /// True when the local patch around `point` (frame pixels) changed
    /// meaningfully compared to `other`, ignoring a 1-column vertical caret
    /// blink and minor compression/anti-aliasing jitter. Supports both 1-plane
    /// luma grids and 3-plane color grids (as emitted by `FrameGate.grid`).
    /// When `allowScaledSameSurface` is true, two grids covering the identical
    /// `DisplayGeometry` at different resolutions (e.g. cruise vs inspect) are
    /// compared in normalized `cols x rows` grid coordinates.
    package func targetChanged(comparedTo other: FrameLumaGrid, around point: (x: Int, y: Int),
                               patchRadius: Int = 16, lumaThreshold: Int = 16,
                               allowCaretBlink: Bool = true,
                               allowScaledSameSurface: Bool = false) -> Bool {
        let cells = cols * rows
        let scaled = width != other.width || height != other.height
        let lhs = scaled ? filtered ?? samples : samples
        let rhs = scaled ? other.filtered ?? other.samples : other.samples
        guard cols > 0, rows > 0, width > 0, height > 0, other.width > 0, other.height > 0,
              cols == other.cols, rows == other.rows, !scaled || allowScaledSameSurface,
              !scaled || (filtered == nil) == (other.filtered == nil),
              lhs.count == samples.count, rhs.count == other.samples.count,
              samples.count == other.samples.count,
              samples.count == cells || samples.count == 3 * cells else { return true }
        let planes = samples.count / cells
        let x0 = max(0, point.x - patchRadius), x1 = min(width - 1, point.x + patchRadius)
        let y0 = max(0, point.y - patchRadius), y1 = min(height - 1, point.y + patchRadius)
        let c0 = max(0, min(cols - 1, x0 * cols / width))
        let c1 = max(0, min(cols - 1, x1 * cols / width))
        let r0 = max(0, min(rows - 1, y0 * rows / height))
        let r1 = max(0, min(rows - 1, y1 * rows / height))
        var changed = 0
        var caretColumn: Int?, previousRow: Int?
        for r in r0...r1 {
            let rowOffset = r * cols
            for c in c0...c1 {
                let idx = rowOffset + c
                var differs = false
                for p in 0..<planes {
                    let off = p * cells + idx
                    if abs(Int(lhs[off]) - Int(rhs[off])) > lumaThreshold {
                        differs = true
                        break
                    }
                }
                if differs {
                    guard allowCaretBlink, changed < 5,
                          caretColumn == nil || (caretColumn == c && previousRow == r - 1) else { return true }
                    changed += 1
                    caretColumn = c
                    previousRow = r
                }
            }
        }
        // Only a contiguous vertical stroke qualifies. A single changed
        // sample may be a status light or a small icon.
        return changed == 1
    }
}

/// Stale-target check (PROTOCOL.md "Ordering and freshness"): drop a command
/// whose frame is older than `staleMs` when the screen changed since.
public struct FrameHistory: Sendable {
    public struct Entry: Equatable, Sendable {
        public var seq: UInt32
        public var ts: Double
        public var changedRect: [Int]?
        public var grid: FrameLumaGrid?
        /// ScreenCaptureKit capture instant on `SessionClock` (at most `ts`), when known.
        public var captured: Double?
        /// Shared display/crop geometry for this frame, when known.
        public var display: DisplayGeometry?

        public var effectiveTs: Double {
            captured.map { min($0, ts) } ?? ts
        }

        public init(seq: UInt32, ts: Double, changedRect: [Int]?, grid: FrameLumaGrid? = nil,
                    captured: Double? = nil, display: DisplayGeometry? = nil) {
            self.seq = seq
            self.ts = ts
            self.changedRect = changedRect
            self.grid = grid
            self.captured = captured.map { min($0, ts) }
            self.display = display
        }
    }

    public var staleMs: Double
    public var capacity: Int
    public private(set) var entries: [Entry] = []
    /// Minimum retained sequence number once at least one frame has been recorded.
    public private(set) var oldestKeptSeq: UInt32?
    /// True once at least one frame has ever been recorded into this history.
    public private(set) var hasRecordedFrames: Bool = false

    public init(staleMs: Double = 1500, capacity: Int = 64) {
        self.staleMs = staleMs
        self.capacity = capacity
    }

    public mutating func record(seq: UInt32, ts: Double, changedRect: [Int]?,
                                grid: FrameLumaGrid? = nil, captured: Double? = nil,
                                display: DisplayGeometry? = nil) {
        let resolvedGrid = grid ?? (changedRect == [] ? entries.last?.grid : nil)
        entries.append(Entry(seq: seq, ts: ts, changedRect: changedRect, grid: resolvedGrid,
                             captured: captured, display: display))
        if entries.count > capacity { entries.removeFirst(entries.count - capacity) }
        hasRecordedFrames = true
        oldestKeptSeq = entries.map(\.seq).min()
    }

    public var latest: Entry? { entries.last }

    /// Monotonic source-capture timestamp for `seq` (`min(captured, ts)`), or nil if unknown.
    public func effectiveTs(for seq: UInt32) -> Double? {
        entries.first(where: { $0.seq == seq })?.effectiveTs
    }

    /// True when the command written against `seq` should be dropped. `point`
    /// is the command's target in frame pixels; when given, only changes that
    /// touch a small box around it count.
    /// Fail-closed: if `seq` is explicitly specified (`!= nil`) and missing from
    /// retained `entries` once frames have been recorded (or `< oldestKeptSeq`),
    /// treat the command as stale rather than silently passing it.
    public func isStale(seq: UInt32?, now: Double, point: (x: Int, y: Int)? = nil, radius: Int = 48) -> Bool {
        guard let seq else { return false }
        guard let base = entries.first(where: { $0.seq == seq }) else {
            if !entries.isEmpty || hasRecordedFrames { return true }
            if let oldest = oldestKeptSeq, seq < oldest { return true }
            return false
        }
        guard (now - base.effectiveTs) * 1000 > staleMs else { return false }
        let later = entries.filter { $0.seq > seq }
        guard !later.isEmpty else { return false }
        guard let p = point else { return true }
        if later.contains(where: { $0.changedRect == nil }) { return true }
        if let baseGrid = base.grid, let latestGrid = later.last?.grid {
            let sameSurface = base.display != nil && base.display == later.last?.display
            return baseGrid.targetChanged(comparedTo: latestGrid, around: p, allowScaledSameSurface: sameSurface)
        }
        for e in later {
            guard let r = e.changedRect else { return true }  // unknown region: assume it changed
            if r.isEmpty { continue }  // heartbeat: nothing changed since the previous frame
            guard r.count == 4 else { return true }
            let hit = p.x + radius >= r[0] && p.x - radius <= r[0] + r[2] && p.y + radius >= r[1] && p.y - radius <= r[1] + r[3]
            if hit { return true }
        }
        return false
    }
}
