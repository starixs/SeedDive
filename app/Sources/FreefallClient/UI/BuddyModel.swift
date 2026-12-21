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
        public var breath: Double = 0  // 0...1
        public var shake: CGFloat = 0
        public var time: Double = 0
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

    var showsPointer: Bool { visible && (!islandMode || previewing || holdUntil != nil) }
    @Published public private(set) var burstStart: Double?

    public var followPointer = true
    /// Global frame of the visible pill (for click routing), set by the view.
    public var pillRect: CGRect?
    public var onStop: (() -> Void)?
    public var onConfirm: ((String, Bool) -> Void)?
    /// Notifies the overlay controller when animation must wake from low-power idle polling.
    public var onNeedsDisplay: (() -> Void)?

    /// True when no animation, countdown, bubble, ink or pointer motion requires 60 Hz redraws.
    public var isIdleStatic: Bool {
        if holdUntil != nil { return false }
        if confirm != nil || bubble != nil || !ink.isEmpty || burstStart != nil { return false }
        if errorStart != nil || stateReset != nil || rawLevel > 0.002 || micLevel > 0.002 { return false }
        if state != .idle { return false }
        if showsPointer && !islandMode && !Theme.Motion.reduce {
            // When the companion pointer is shown and idle with motion enabled, its spring must be settled.
            return abs(velocity.x) < 0.5 && abs(velocity.y) < 0.5
        }
        return true
    }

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
    }

    @Published public private(set) var holdUntil: Double?
    @Published private var previewID: String?
    public var previewing: Bool { previewID != nil }

    /// Guide and safety markers stay fixed without moving the system pointer.
    public func point(to target: CGPoint, hold: Double = BuddyModel.guideInkSeconds) {
        previewID = nil
        holdUntil = Self.now + hold
        placeMarker(at: target)
    }

    func preview(to target: CGPoint, commandID: String) {
        holdUntil = nil
        previewID = commandID
        placeMarker(at: target)
    }

    private func placeMarker(at target: CGPoint) {
        velocity = .zero
        pose.tip = target
        onNeedsDisplay?()
    }

    func cancelPreview(commandID: String? = nil) {
        guard let previewID, commandID == nil || commandID == previewID else { return }
        let pointer = Displays.pointer
        self.previewID = nil
        placeMarker(at: CGPoint(x: pointer.x + Theme.Buddy.restOffset.width, y: pointer.y + Theme.Buddy.restOffset.height))
    }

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

        if let h = holdUntil, t >= h {
            holdUntil = nil
            if followPointer { p.tip = CGPoint(x: pointer.x + Theme.Buddy.restOffset.width, y: pointer.y + Theme.Buddy.restOffset.height) }
        } else if showsPointer && !islandMode && followPointer && !previewing && holdUntil == nil && state != .working && state != .waiting {
            // Critically-damped-ish spring toward pointer + rest offset.
            let target = CGPoint(x: pointer.x + Theme.Buddy.restOffset.width, y: pointer.y + Theme.Buddy.restOffset.height)
            let k = 120.0, damp = 2 * sqrt(k) * 0.72
            let ax = k * (target.x - p.tip.x) - damp * velocity.x
            let ay = k * (target.y - p.tip.y) - damp * velocity.y
            velocity = CGPoint(x: velocity.x + ax * dt, y: velocity.y + ay * dt)
            p.tip = CGPoint(x: p.tip.x + velocity.x * dt, y: p.tip.y + velocity.y * dt)
        }
        // idle breathing 2 s after the last state change (only when the classic guide pointer is visible)
        if showsPointer && !islandMode && !Theme.Motion.reduce, t - lastStateChange > 2 {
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
        if ink.contains(where: { $0.until < t }) { ink.removeAll { $0.until < t } }
        if let b = burstStart, t - b > 0.7 { burstStart = nil }
        let timeDriven = confirm != nil || bubble != nil
            || !ink.isEmpty || burstStart != nil || errorStart != nil
            || stateReset != nil || micLevel > 0.002 || rawLevel > 0.002
            || (showsPointer && !islandMode && state != .idle)
        let moved = abs(p.tip.x - pose.tip.x) > 0.05 || abs(p.tip.y - pose.tip.y) > 0.05
            || abs(p.shake - pose.shake) > 0.05
        let breathChanged = showsPointer && !islandMode && abs(p.breath - pose.breath) > 0.01
        if timeDriven || moved || breathChanged || wasShowingPointer != showsPointer || pose.time == 0 {
            pose = p
        }
        // A timeout can dismiss a preview and update the pose.
        if let c = confirm, c.remaining(at: t) <= 0 { answerConfirm(false) }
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
