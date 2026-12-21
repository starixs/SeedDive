import AppKit
import Combine
import FreefallCore
import QuartzCore
import SwiftUI

/// State of the companion and everything around it (label pill, bubble,
/// confirmation pill, ink). Positions are Quartz global points. Advanced at
/// 60 Hz by `OverlayController`; views read `pose` and the published fields.
public final class BuddyModel: ObservableObject {
    public struct Pose: Equatable {
        public var tip: CGPoint = .zero
        public var tilt: Double = 0
        public var scale: Double = 1
        public var breath: Double = 0  // 0...1
        public var trail: [TrailDot] = []
        public var shake: CGFloat = 0
        public var time: Double = 0
    }

    public struct TrailDot: Equatable, Identifiable {
        public var id: Int
        public var point: CGPoint
        public var size: CGFloat
        public var alpha: Double
    }

    public struct Bubble: Equatable {
        public enum Style: Equatable { case transcript, say }
        public var text: String
        public var style: Style
        public var start: Double
        /// Characters visible at `time` (type-on 22 ms per char, capped 0.9 s).
        public func visible(at time: Double) -> Int {
            guard style == .say else { return text.count }
            let per = min(0.022, 0.9 / Double(max(1, text.count)))
            return min(text.count, max(0, Int((time - start) / per)))
        }
        /// Reading duration (seconds) tailored for both space-delimited languages and CJK scripts.
        public static func readingSeconds(for text: String) -> Double {
            var cjkCount = 0
            var nonCJK = ""
            for scalar in text.unicodeScalars {
                let v = scalar.value
                let isCJK = (0x2E80...0x9FFF).contains(v)
                    || (0xF900...0xFAFF).contains(v)
                    || (0x3040...0x30FF).contains(v)
                    || (0xAC00...0xD7AF).contains(v)
                if isCJK {
                    cjkCount += 1
                    nonCJK.append(" ")
                } else {
                    nonCJK.unicodeScalars.append(scalar)
                }
            }
            let words = Double(nonCJK.split(whereSeparator: \.isWhitespace).count)
            let hold = 3.0 + Double(cjkCount) * 0.16 + words * 0.04
            return min(12.0, hold)
        }
        public func expired(at time: Double) -> Bool {
            guard style == .say else { return false }
            let typed = min(0.9, 0.022 * Double(text.count))
            return time > start + typed + Self.readingSeconds(for: text) + Theme.Duration.slow
        }
        public func opacity(at time: Double) -> Double {
            guard style == .say else { return 1 }
            let typed = min(0.9, 0.022 * Double(text.count))
            let fadeStart = start + typed + Self.readingSeconds(for: text)
            return time < fadeStart ? 1 : max(0, 1 - (time - fadeStart) / Theme.Duration.slow)
        }
    }

    public struct Confirm: Equatable {
        public var id: String
        public var summary: String
        public var voice: Bool = false
        public var total: Double
        public var start: Double
        public var pausedFor: Double = 0
        public var hoverStart: Double?
        /// Keep the spoken deadline in step with both visible timers, including a hover pause.
        public static func spokenCountdown(remaining: Double, paused: Bool) -> String {
            guard remaining > 0 else { return tr("StarDive 确认已超时。", "StarDive confirmation timed out.") }
            let seconds = Int(remaining.rounded(.up))
            let time = seconds == 1 ? "1 second" : "\(seconds) seconds"
            return paused
                ? tr("倒计时已暂停，恢复后 \(seconds) 秒将自动拒绝。", "Timer paused with \(time) until automatic decline.")
                : tr("\(seconds) 秒后自动拒绝。", "Automatically declines in \(time).")
        }

        static func spokenPrompt(_ summary: String, remaining: Double, paused: Bool = false) -> String {
            let note = spokenCountdown(remaining: remaining, paused: paused)
            guard remaining > 0 else { return note }
            let action = summary.trimmingCharacters(in: .whitespacesAndNewlines)
            let stop = action.last.map { ".?!。？！".contains($0) } == true ? "" : tr("。", ".")
            return tr("StarDive 请求确认。\(action)\(stop) \(note)", "StarDive asks permission. \(action)\(stop) \(note)")
        }

        public func remaining(at time: Double) -> Double {
            let paused = pausedFor + (hoverStart.map { time - $0 } ?? 0)
            return max(0, total - (time - start - paused))
        }
    }

    /// A drawing on the overlay. Shapes: circle, rect (inspect), highlight,
    /// arrow (from `rect.origin` to `end`), label (a bubble next to `rect`),
    /// text. Fades out over its last `fade` seconds.
    public struct Ink: Identifiable, Equatable {
        public var id = UUID()
        public var shape: String
        public var rect: CGRect  // global points
        public var color: Color
        public var until: Double
        public var text: String?
        /// Arrow head, global points.
        public var end: CGPoint?
        /// Draw only inside these rects (the target app's windows, global
        /// points); nil draws anywhere.
        public var clip: [CGRect]?
        public var fade: Double = 0.8

        public func opacity(at t: Double) -> Double {
            guard fade > 0 else { return t < until ? 1 : 0 }
            return max(0, min(1, (until - t) / fade))
        }
    }

    /// How long Guide ink and points stay up (seconds), fading at the end.
    public static let guideInkSeconds = 6.0

    @Published public var state: BuddyState = .idle
    @Published public var labelText: String = ""
    @Published public private(set) var pose = Pose()
    @Published public var bubble: Bubble?
    @Published public var confirm: Confirm?
    @Published public var micLevel: Double = 0
    @Published public var ink: [Ink] = []
    @Published public var visible = true
    @Published public var questionPoints: [CGPoint] = []
    @Published var islandMode = false

    // A working label alone has no coordinates. Only show a real target,
    // keeping it still for a short beat after landing, even with Reduce Motion.
    private var landedUntil: Double?
    private var presentingTarget: Bool {
        if let holdUntil { return pose.time < holdUntil }
        if previewing { return flight != nil || state == .waiting }
        return flightRipples && (flight != nil || (landedUntil.map { pose.time < $0 } ?? false))
    }

    var showsPointer: Bool { visible && (!islandMode || presentingTarget) }
    @Published public private(set) var burstStart: Double?
    @Published public private(set) var ripple: (point: CGPoint, time: Double)? {
        didSet {}
    }

    public var followPointer = true
    /// Global frame of the visible pill (for click routing), set by the view.
    public var pillRect: CGRect?
    public var onStop: (() -> Void)?
    public var onConfirm: ((String, Bool) -> Void)?
    /// Notifies the overlay controller when animation must wake from low-power idle polling.
    public var onNeedsDisplay: (() -> Void)?

    /// True when no animation, countdown, bubble, ink or pointer motion requires 60 Hz redraws.
    public var isIdleStatic: Bool {
        if flight != nil || tracePath != nil || !landing.isEmpty { return false }
        if holdUntil != nil || landedUntil != nil { return false }
        if confirm != nil || bubble != nil || !ink.isEmpty || ripple != nil || burstStart != nil { return false }
        if errorStart != nil || stateReset != nil || rawLevel > 0.002 || micLevel > 0.002 { return false }
        if state != .idle { return false }
        if showsPointer && !islandMode && !Theme.Motion.reduce {
            // When the companion pointer is shown and idle with motion enabled, its spring must be settled.
            return abs(velocity.x) < 0.5 && abs(velocity.y) < 0.5
        }
        return true
    }

    var flight: Flight?
    var landing: [(Double, () -> Void)] = []
    var velocity = CGPoint.zero
    var lastAdvance: Double = 0
    var lastStateChange: Double = 0
    var errorStart: Double?
    var stateReset: Double?
    var rawLevel: Double = 0

    public init(initialPointer: CGPoint? = nil) {
        let p = initialPointer ?? Displays.pointer
        pose.tip = CGPoint(x: p.x + Theme.Buddy.restOffset.width, y: p.y + Theme.Buddy.restOffset.height)
    }

    public static var now: Double { CACurrentMediaTime() }

    // MARK: - Commands from the session

    public func setLabel(_ label: String, detail: String? = nil) {
        let s = BuddyState(label: label)
        set(state: s, text: s == .working ? String((detail ?? label).prefix(28)) : (s == .idle ? "" : label))
    }

    public func set(state s: BuddyState, text: String? = nil) {
        onNeedsDisplay?()
        let changed = s != state
        state = s
        labelText = text ?? s.word
        if changed {
            lastStateChange = Self.now
            let status = labelText.isEmpty || labelText == s.word ? s.localizedWord : labelText
            Announcer.shared.announce(tr("StarDive，\(status)", "StarDive is \(status)"))
        }
        errorStart = s == .error ? Self.now : nil
        if s == .done { burstStart = Self.now }
        stateReset = (s == .error || s == .done) ? Self.now + 4 : nil
        if s != .waiting, let c = confirm {
            // Never drop a pending confirmation silently: the brain is blocked
            // on the reply. Leaving the waiting state answers no.
            confirm = nil
            cancelPreview()  // the previewed line will not run
            onConfirm?(c.id, false)
        }
    }

    /// A few plain words on the pill: 40 characters at most, never cut mid-word.
    public func showError(_ text: String) { set(state: .error, text: CompanionNotice.fit(text)) }

    public func say(_ text: String) { onNeedsDisplay?(); bubble = Bubble(text: text, style: .say, start: Self.now) }
    public func transcript(_ text: String) { onNeedsDisplay?(); bubble = Bubble(text: text, style: .transcript, start: Self.now) }

    /// Who answered the confirmation pill; logged with every approval.
    public enum ConfirmSource: String, Sendable {
        case click, key, voice
        case accessibility = "accessibility action"
        case program  // StarDive itself: a time-out, a state change, a demo
    }

    /// No approval counts in the first `approveSettle` seconds of a pill: an
    /// input already on its way (a Return from the agent's typed line, a
    /// click near where the pill appears) cannot press it.
    public static let approveSettle = 0.5
    var clock: () -> Double = { BuddyModel.now }
    /// Why the input being handled now cannot be the user's (it was posted
    /// by StarDive, or the executor is acting), or nil.
    var injectedReason: () -> String? = { BuddyModel.liveInjectedReason() }
    /// Local log lines (approvals and ignored approvals, with their source).
    public var onLog: ((String) -> Void)?

    static func liveInjectedReason() -> String? {
        if let e = (NSApp as NSApplication?)?.currentEvent, InjectedInput.isOurs(e.cgEvent) {
            return "the event was posted by StarDive"
        }
        return InjectedInput.shared.posting ? "StarDive was posting input" : nil
    }

    /// Why this approval does not count, or nil.
    static func approvalRefusal(sinceShown: Double, injected: String?) -> String? {
        if sinceShown < approveSettle { return "it came less than \(approveSettle) s after the pill appeared" }
        return injected
    }

    public func requestConfirm(id: String, summary: String, countdown: Double, voice: Bool = false) {
        onNeedsDisplay?()
        let total = max(1, countdown)
        confirm = Confirm(id: id, summary: summary, voice: voice, total: total, start: clock())
        set(state: .waiting, text: "Waiting for you")
        Announcer.shared.announce(Confirm.spokenPrompt(summary, remaining: total), high: true)
    }

    /// A "no" always counts. A "yes" counts only from the user: never in the
    /// first `approveSettle` seconds, never from input StarDive posted.
    public func answerConfirm(_ approved: Bool, source: ConfirmSource = .program) {
        guard let c = confirm else { return }
        if approved {
            if let why = Self.approvalRefusal(sinceShown: clock() - c.start, injected: injectedReason()) {
                onLog?("confirmation \(c.id): approval by \(source.rawValue) ignored: \(why)")
                return
            }
            onLog?("confirmation \(c.id) approved (\(source.rawValue))")
        }
        confirm = nil
        if !approved { cancelPreview() }  // declined or timed out: the previewed line will not run
        onConfirm?(c.id, approved)
        set(state: approved ? .working : .idle)
    }

    public func hoverConfirm(_ inside: Bool) {
        guard var c = confirm else { return }
        let t = Self.now
        if inside, c.hoverStart == nil { c.hoverStart = t }
        if !inside, let h = c.hoverStart { c.pausedFor += t - h; c.hoverStart = nil }
        confirm = c
    }

    public func setMicLevel(_ level: Double) {
        let next = min(1, max(0, level))
        if abs(next - rawLevel) > 0.002 { onNeedsDisplay?() }
        rawLevel = next
    }

    public func draw(_ i: Ink) {
        onNeedsDisplay?()
        ink.append(i)
        if ink.count > 24 { ink.removeFirst(ink.count - 24) }
    }

    /// `clear`, and Esc: every drawing goes at once.
    public func clearInk() {
        if !ink.isEmpty { ink.removeAll() }
        holdUntil = nil
        tracePath = nil
    }

    /// While set and in the future, the companion stays where it landed
    /// instead of following the pointer (a Guide point).
    public private(set) var holdUntil: Double?

    /// Guide: fly to a target and stay there for `hold` seconds. The user's
    /// real pointer never moves: only the overlay does.
    public func point(to target: CGPoint, hold: Double = BuddyModel.guideInkSeconds) {
        fly(to: target)
        holdUntil = Self.now + hold + (flight?.duration ?? 0)
    }

    /// The current flight (or where it parked) is a gate preview: nothing was
    /// clicked, so it lands with no ripple and `cancelPreview` takes it back.
    public private(set) var previewing = false
    /// Whether the current flight ends with a click ripple.
    var flightRipples = true

    /// The gate is deciding a line that acts at `target`: fly there now, as
    /// feedback only. No ripple on landing; the line itself, if it comes,
    /// flies again with the normal `fly(to:)`.
    public func preview(to target: CGPoint) {
        fly(to: target)
        flightRipples = false
        previewing = true
    }

    /// The previewed line will not run (blocked, declined, timed out, stopped,
    /// or dropped by the brain): end the flight and go back to the pointer,
    /// instead of staying parked on a target nothing acts on. No ripple.
    public func cancelPreview(pointer: CGPoint = Displays.pointer) {
        guard previewing else { return }
        previewing = false
        holdUntil = nil
        let home = CGPoint(x: pointer.x + Theme.Buddy.restOffset.width, y: pointer.y + Theme.Buddy.restOffset.height)
        var p = pose
        p.trail = []
        p.tilt = 0
        p.scale = 1
        if Theme.Motion.reduce {
            p.tip = home
            flight = nil
        } else {
            flight = Flight.plan(from: p.tip, to: home, at: Self.now)
        }
        pose = p
        flightRipples = false
    }

    /// Fly the tip to a global point; `then` runs 50 ms after landing (the click).
    public func fly(to target: CGPoint, then: (() -> Void)? = nil) {
        onNeedsDisplay?()
        let t = Self.now
        holdUntil = nil
        previewing = false
        flightRipples = true
        landedUntil = nil
        if Theme.Motion.reduce {
            landedUntil = t + 0.24
            pose.tip = target
            flight = nil
            if let then { landing.append((t + 0.15, then)) }
            return
        }
        flight = Flight.plan(from: pose.tip, to: target, at: t)
        if let then, let f = flight { landing.append((f.startTime + f.duration + 0.05, then)) }
    }

    /// Ink: fly to the start of `points`, then move along them for `duration`
    /// seconds, like a hand holding the pen. Returns when the ink starts
    /// (seconds from now). Reduce Motion: no flight, no trace, 0.
    @discardableResult
    public func trace(_ points: [CGPoint], duration: Double) -> Double {
        guard let first = points.first, !Theme.Motion.reduce else { return 0 }
        fly(to: first)
        let t = Self.now
        let begin = (flight.map { $0.startTime + $0.duration } ?? t) + 0.05
        tracePath = (points, begin, duration)
        holdUntil = begin + duration + 1.5
        return begin - t
    }

    var tracePath: (points: [CGPoint], start: Double, duration: Double)?

    /// Async variant for the executor: returns once the pointer has landed.
    public func flyAndLand(to target: CGPoint) async {
        await withCheckedContinuation { (c: CheckedContinuation<Void, Never>) in
            DispatchQueue.main.async { self.fly(to: target) { c.resume() } }
        }
    }

    public func clickRipple(at p: CGPoint) { ripple = (p, Self.now) }

    // MARK: - Frame step

    public func advance(pointer: CGPoint, now t: Double = BuddyModel.now) {
        let wasShowingPointer = showsPointer
        let dt = lastAdvance == 0 ? 1.0 / 60 : min(0.05, t - lastAdvance)
        lastAdvance = t
        var p = pose
        p.time = t
        // mic level: 40 ms attack, 180 ms release
        let tau = rawLevel > micLevel ? 0.04 : 0.18
        let lv = micLevel + (rawLevel - micLevel) * (1 - exp(-dt / tau))
        if abs(lv - micLevel) > 0.002 { micLevel = lv }

        if let tr = tracePath, t >= tr.start, flight.map({ $0.finished(at: t) }) ?? true {
            flight = nil  // landed on the pen's start
            let done = t >= tr.start + tr.duration
            p.tip = (done ? tr.points.last : Polyline.point(tr.points, at: (t - tr.start) / max(tr.duration, 0.01))) ?? p.tip
            p.trail = []
            p.tilt = 0
            p.scale = 1
            if done { tracePath = nil }
        } else if let f = flight {
            let pz = f.pose(at: t)
            p.tip = pz.point
            p.tilt = pz.tilt
            p.scale = pz.scale
            p.trail = f.trail(at: t).enumerated().map { TrailDot(id: $0.offset, point: $0.element.0, size: $0.element.1, alpha: $0.element.2) }
            if f.finished(at: t) {
                flight = nil
                p.trail = []
                p.tilt = 0
                p.scale = 1
                if flightRipples {
                    landedUntil = t + 0.24
                    ripple = (f.end, t)
                }
            }
        } else if showsPointer && !islandMode && followPointer && state != .working && state != .waiting && !(holdUntil.map { t < $0 } ?? false) {
            // Critically-damped-ish spring toward pointer + rest offset.
            let target = CGPoint(x: pointer.x + Theme.Buddy.restOffset.width, y: pointer.y + Theme.Buddy.restOffset.height)
            let k = 120.0, damp = 2 * sqrt(k) * 0.72
            let ax = k * (target.x - p.tip.x) - damp * velocity.x
            let ay = k * (target.y - p.tip.y) - damp * velocity.y
            velocity = CGPoint(x: velocity.x + ax * dt, y: velocity.y + ay * dt)
            p.tip = CGPoint(x: p.tip.x + velocity.x * dt, y: p.tip.y + velocity.y * dt)
            p.trail = []
        }
        // landing callbacks
        if !landing.isEmpty {
            let due = landing.filter { $0.0 <= t }
            landing.removeAll { $0.0 <= t }
            due.forEach { $0.1() }
        }
        // idle breathing 2 s after the last state change (only when the classic guide pointer is visible)
        if showsPointer && !islandMode && !Theme.Motion.reduce, flight == nil, t - lastStateChange > 2 {
            p.breath = (1 - cos(2 * .pi * (t - lastStateChange - 2) / Theme.Buddy.breathPeriod)) / 2
        } else {
            p.breath = 0
        }
        // error shake: 3 cycles, 6 pt, 0.4 s
        if let e = errorStart, t - e < 0.4, !Theme.Motion.reduce {
            p.shake = 6 * sin((t - e) / 0.4 * 3 * 2 * .pi) * (1 - (t - e) / 0.4)
        } else {
            p.shake = 0
        }
        if let r = stateReset, t > r { stateReset = nil; set(state: .idle, text: "") }
        if let b = bubble, b.expired(at: t) { bubble = nil }
        if let c = confirm, c.remaining(at: t) <= 0 { answerConfirm(false) }  // time-out means no
        if ink.contains(where: { $0.until < t }) { ink.removeAll { $0.until < t } }
        if let h = holdUntil, t >= h { holdUntil = nil; velocity = .zero }
        if let l = landedUntil, t >= l { landedUntil = nil }
        if let r = ripple, t - r.time > 0.6 { ripple = nil }
        if let b = burstStart, t - b > 0.7 { burstStart = nil }
        let timeDriven = flight != nil || tracePath != nil || confirm != nil || bubble != nil
            || !ink.isEmpty || ripple != nil || burstStart != nil || errorStart != nil
            || stateReset != nil || micLevel > 0.002 || rawLevel > 0.002
            || (showsPointer && !islandMode && state != .idle)
        let moved = abs(p.tip.x - pose.tip.x) > 0.05 || abs(p.tip.y - pose.tip.y) > 0.05
            || abs(p.tilt - pose.tilt) > 0.05 || abs(p.scale - pose.scale) > 0.002
            || abs(p.shake - pose.shake) > 0.05 || p.trail != pose.trail
        let breathChanged = showsPointer && !islandMode && abs(p.breath - pose.breath) > 0.01
        if timeDriven || moved || breathChanged || wasShowingPointer != showsPointer || pose.time == 0 {
            pose = p
        }
    }
}

/// VoiceOver announcements, throttled to one per 1.5 s (high priority skips the throttle).
public final class Announcer {
    public static let shared = Announcer()
    var last: Double = 0
    public func announce(_ text: String, high: Bool = false) {
        let t = CACurrentMediaTime()
        guard high || t - last > 1.5 else { return }
        last = t
        let priority: NSAccessibilityPriorityLevel = high ? .high : .medium
        NSAccessibility.post(element: NSApp as Any, notification: .announcementRequested,
                             userInfo: [.announcement: text, .priority: priority.rawValue])
    }
}
