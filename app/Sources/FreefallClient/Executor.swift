import AppKit
import ApplicationServices
import Foundation
import FreefallCore

/// What happened when one command ran.
public struct ExecOutcome: Sendable {
    public var ok: Bool
    public var error: String?
    /// How it was done: "ax-press", "ax-focus", "ax-insert", "ax-value", "ax-confirm", "pid-events",
    /// "hid-events", "virtual", "noop".
    public var via: String
    /// Session-clock time when the OS event (or AX call) was issued.
    public var postedAt: Double?
    /// AX read-back and other facts for `computer.command.results.observed`.
    public var observed: [String: String]
    /// The OS events this command maps to.
    public var planned: [OSEvent]
    /// Global target point, when the command has one.
    public var cursor: CGPoint?
    /// For the user only (client log, pill), never sent to the brain: may
    /// name other apps, e.g. "Blocked by Slack".
    public var localNote: String?
    /// `point #N`: the element's frame now (global points), for the overlay.
    /// Local only, never sent.
    public var area: CGRect?

    public init(ok: Bool, error: String? = nil, via: String, postedAt: Double? = nil, observed: [String: String] = [:],
                planned: [OSEvent] = [], cursor: CGPoint? = nil)
    {
        self.ok = ok
        self.error = error
        self.via = via
        self.postedAt = postedAt
        self.observed = observed
        self.planned = planned
        self.cursor = cursor
    }

    public var observedJSON: JSONValue {
        var o: [String: JSONValue] = ["via": .string(via)]
        for (k, v) in observed { o[k] = .string(v) }
        return .object(o)
    }
}

/// Runs parsed commands in one of two modes.
///
/// * drive (default): real `CGEventPost` to the HID stream (moves the pointer).
/// * background: AX first (press, focus, insert text, confirm), else
///   `CGEventPostToPid` to the target app; the real pointer never moves.
///
/// Tracks held keys and buttons and releases them on stop, NACK or crash.
/// Every posted event carries `StarDive.eventTag`.
public final class Executor {
    public var mode: InputMode
    var linkedDisplay: DisplayGeometry?
    var focusedBounds: (pid_t) -> CGRect? = { pid in
        let root = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(root.element, 0.1)
        guard let focused = root.focused, focused.pid == pid else { return nil }
        return focused.frame ?? root.node(kAXFocusedWindowAttribute)?.frame
    }

    /// Frame coordinates cannot constrain a keystroke. Check its actual
    /// destination on each chunk, including two windows of the same app.
    func acceptsLinkedKey(_ pid: pid_t?) -> Bool {
        guard let display = linkedDisplay else { return true }
        guard let pid, pid != ownPID, let rect = focusedBounds(pid),
              !rect.isEmpty, !rect.isInfinite, !rect.isNull else { return false }
        return CGRect(x: display.x, y: display.y, width: display.widthPt, height: display.heightPt).contains(rect)
    }
    /// App name or bundle id to aim background input at; nil = the app under the point.
    public var targetApp: String?
    /// Optional client-side AX pre-click guard (`ClickPacing` countdown) for zero-server-gate modes.
    public var localAXGuard: LocalAXGuard?
    public let poster: EventPoster
    public let clock: SessionClock
    private let stateLock = NSLock()
    /// Fine-grained lock serializing `postAll` event dispatch + `held` updates
    /// against `releaseAll()`, while keeping `cancel()` strictly on `stateLock`
    /// so `cancel()` can run re-entrantly or from `CGEventTap` without deadlocking.
    private let postLock = NSLock()
    private var _held = HeldState()
    public var held: HeldState {
        get { stateLock.withLock { _held } }
        set { stateLock.withLock { _held = newValue } }
    }
    private var _cancelled = false
    /// Set by `cancel()` on stop/takeover so polling loops abort immediately.
    public var cancelled: Bool {
        get { stateLock.withLock { _cancelled } }
        set { stateLock.withLock { _cancelled = newValue } }
    }
    public func cancel() { cancelled = true }
    /// Where the last posted pointer event went, and where the held mouse
    /// button went down (global points). A stop lets go there, not over
    /// whatever the pointer was dragged onto.
    private var _lastPoint: CGPoint?
    var lastPoint: CGPoint? {
        get { stateLock.withLock { _lastPoint } }
        set { stateLock.withLock { _lastPoint = newValue } }
    }
    private var _pressedAt: CGPoint?
    public var pressedAt: CGPoint? {
        get { stateLock.withLock { _pressedAt } }
        set { stateLock.withLock { _pressedAt = newValue } }
    }
    /// Our own pid, never targeted.
    let ownPID = ProcessInfo.processInfo.processIdentifier
    /// Where the last pid-targeted command went (keyboard follows the last click).
    private var _lastPID: pid_t?
    public var lastPID: pid_t? {
        get { stateLock.withLock { _lastPID } }
        set { stateLock.withLock { _lastPID = newValue } }
    }
    /// Background mode tries AX before events. Off = always CGEventPostToPid.
    public var preferAX = true
    /// OS events actually posted (not planned), for proofs and tests.
    private var _postedCount = 0
    public private(set) var postedCount: Int {
        get { stateLock.withLock { _postedCount } }
        set { stateLock.withLock { _postedCount = newValue } }
    }
    /// Only the next command can use a verified background Cmd+A.
    private var _selectedAll: SelectedAll?
    private(set) var selectedAll: SelectedAll? {
        get { stateLock.withLock { _selectedAll } }
        set { stateLock.withLock { _selectedAll = newValue } }
    }
    /// Drive mode with a target app refuses clicks that would land on another
    /// app's window. Sessions set this from the capture mode: on in Private
    /// mode, off when the whole screen is shared (the agent may act on any window).
    public var restrictClicksToTarget = true
    /// Drive mode with a target app: every on-screen window that can take the
    /// click now, front to back, marked when the target owns it; nil when the
    /// target is not running. Replaceable in tests.
    public lazy var windowStack: () -> [StackedWindow]? = { [unowned self] in
        guard let name = self.targetApp, let pid = Apps.find(name)?.processIdentifier else { return nil }
        guard let info = CGWindowListCopyWindowInfo([.optionOnScreenOnly, .excludeDesktopElements], kCGNullWindowID) as? [[String: Any]] else {
            return []
        }
        let own = OwnWindows.snapshot()
        return Self.clickStack(info, target: pid, own: self.ownPID, ownClickThrough: own.clickThrough, ownTakingClicks: own.takingClicks)
    }

    /// The windows a HID click can land on, front to back, from
    /// CGWindowListCopyWindowInfo rows (already front to back, all layers):
    /// floating panels, banners, the Dock, menus and popovers count like any
    /// window, so another app's on top of the target blocks the point. Rows
    /// with alpha 0 are dropped. StarDive's own windows are dropped only when
    /// they ignore mouse events (`ownClickThrough`, by window number), and
    /// the parts of those that still take clicks (`ownTakingClicks`, Quartz
    /// global points) go on top as blocking.
    static func clickStack(_ info: [[String: Any]], target pid: pid_t, own: pid_t,
                           ownClickThrough: Set<Int>, ownTakingClicks: [CGRect]) -> [StackedWindow] {
        var out = ownTakingClicks.map {
            StackedWindow(x: Double($0.minX), y: Double($0.minY), w: Double($0.width), h: Double($0.height), isTarget: false, owner: "StarDive")
        }
        for w in info {
            guard let b = w[kCGWindowBounds as String] as? [String: CGFloat] else { continue }
            if let a = (w[kCGWindowAlpha as String] as? NSNumber)?.doubleValue, a <= 0 { continue }
            let owner = (w[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value
            if owner == own, let n = (w[kCGWindowNumber as String] as? NSNumber)?.intValue, ownClickThrough.contains(n) { continue }
            out.append(StackedWindow(x: Double(b["X"] ?? 0), y: Double(b["Y"] ?? 0), w: Double(b["Width"] ?? 0), h: Double(b["Height"] ?? 0),
                                     isTarget: owner == pid && owner != own, owner: w[kCGWindowOwnerName as String] as? String))
        }
        return out
    }
    /// The `off_target_window` error line for the brain, plus a note for the
    /// user only. Another app's name never goes to the brain or a model: the
    /// error says just "blocked by another app's window", and the owner's name
    /// (kCGWindowOwnerName; "Window Server" for the menu bar) goes into the
    /// local note for the client log and the pill.
    static func offTarget(app: String, blocker: StackedWindow?) -> (error: String, localNote: String?) {
        guard let blocker else {
            return ("off_target_window: that point is not on a visible part of \(app)'s windows (a gap or the border "
                + "around them); aim inside a visible part of the app", nil)
        }
        let name = blocker.owner.flatMap { $0.isEmpty ? nil : $0 }
        return ("off_target_window: blocked by another app's window", name.map { "Blocked by \($0)" } ?? "Blocked by another window")
    }

    /// The real pointer (Quartz points), where a press without a point lands.
    public var pointerLocation: () -> (x: Double, y: Double) = {
        let p = CGEvent(source: nil)?.location ?? .zero
        return (Double(p.x), Double(p.y))
    }

    /// The frontmost app's pid: where drive-mode key events land.
    public var frontmostPID: () -> pid_t? = { Apps.frontmost?.processIdentifier }
    /// Private mode: the process instance capture is bound to (the app the
    /// user shares). The session sets it; nil falls back to the target app
    /// by name, taken once per command.
    public var boundTarget: () -> ProcessIdentity? = { nil }
    /// The process instance is still the one running under its pid.
    public var targetAlive: (ProcessIdentity) -> Bool = { ProcessIdentity.stillBound($0, current: ProcessIdentity.of($0.pid)) }

    lazy var screenClickProcess: (CGPoint) -> ProcessIdentity? = { [unowned self] point in
        Apps.pidAt(point, excluding: [self.ownPID]).flatMap { ProcessIdentity.of($0) }
    }

    // Resolve the process before reading any AX attributes. Private capture
    // never falls back to a name, a previous click or the frontmost window.
    func clickProcess(at point: CGPoint) -> ProcessIdentity? {
        let process: ProcessIdentity?
        if targetApp != nil {
            process = restrictClicksToTarget ? boundTarget() : keyTarget()
        } else {
            process = screenClickProcess(point)
        }
        guard let process, process.pid != ownPID, targetAlive(process) else { return nil }
        return process
    }

    func keyTarget() -> ProcessIdentity? {
        if let bound = boundTarget() { return bound }
        return targetApp.flatMap { Apps.find($0)?.processIdentifier }.flatMap { ProcessIdentity.of($0) }
    }

    struct TargetLeftFront: Error {}
    struct FinalReviewVetoed: Error { let error: String }
    public enum WindowCheck { case ready, advanced, denied }
    /// Keys refused before they are posted; `message` is the outcome's error.
    struct RefusedKeys: Error { let message: String }
    static let sessionChordRefused = "bad_command: system chord (lock, log out or Force Quit) is never sent"
    static let appOnlyChordRefused = "bad_command: system shortcut (app search, app switcher, screenshot, Dock, "
        + "VoiceOver or a focus key) is not sent while keys go only to the shared app"
    static let modifiedTypeRefused = "bad_command: text is not typed while cmd or control is held (it would run "
        + "shortcuts); release them first"
    /// Chords loginwindow handles even when posted to one process (control+cmd+q
    /// posted to one pid locked a Mac): refused in every acting mode.
    static let sessionChords: [Set<String>] = [
        ["control", "cmd", "q"], ["cmd", "shift", "q"], ["cmd", "option", "shift", "q"],
        ["cmd", "option", "escape"], ["cmd", "option", "shift", "escape"],
    ]
    /// System shortcuts refused where keys go only to the shared app (Private
    /// Drive, Background), whether or not posting to a process reaches the
    /// system: app search, the app switcher, screenshots, the Dock, VoiceOver
    /// and the keyboard focus keys (menu bar, Dock, status menus).
    static let appOnlyChords: [Set<String>] = [
        ["cmd", "space"], ["cmd", "option", "space"], ["cmd", "tab"], ["cmd", "shift", "tab"],
        ["cmd", "option", "d"], ["cmd", "f5"], ["cmd", "option", "f5"],
        ["control", "f2"], ["control", "f3"], ["control", "f8"],
    ] + ["3", "4", "5"].flatMap { k -> [Set<String>] in [["cmd", "shift", k], ["cmd", "shift", "control", k]] }
    /// The chord as compared: names normalized, right-hand modifiers as left,
    /// fn and globe dropped (only control, cmd, option, shift and the main key count).
    static func chordKeys(_ keys: [String]) -> Set<String> {
        Set(keys.compactMap { name in
            let k = Keys.normalize(name) ?? name.lowercased()
            let base = k.hasPrefix("right") && k != "right" ? String(k.dropFirst(5)) : k
            return base == "fn" || base == "globe" ? nil : base
        })
    }
    /// Why these keys down together are never sent, or nil.
    static func refusedChord(_ keys: [String], appOnly: Bool) -> String? {
        let set = chordKeys(keys)
        if sessionChords.contains(set) { return sessionChordRefused }
        return appOnly && appOnlyChords.contains(set) ? appOnlyChordRefused : nil
    }
    static func isSessionChord(_ keys: [String]) -> Bool { sessionChords.contains(chordKeys(keys)) }
    /// Keys go only to the shared app: Private Drive and Background.
    var keysStayInApp: Bool { mode == .background || (mode == .drive && targetApp != nil && restrictClicksToTarget) }
    /// cmd or control is down, so typed text would run shortcuts.
    var shortcutModifierHeld: Bool { !Self.chordKeys(held.keys).isDisjoint(with: ["cmd", "control"]) }
    static let shortcutFlags = (Keys.modifierFlags["cmd"] ?? 0) | (Keys.modifierFlags["control"] ?? 0)
    /// Private Drive: the shared app's pid once keys went to it.
    private var _keyPID: pid_t?
    var keyPID: pid_t? {
        get { stateLock.withLock { _keyPID } }
        set { stateLock.withLock { _keyPID = newValue } }
    }
    static func isKey(_ e: OSEvent) -> Bool { e.kind == .keyDown || e.kind == .keyUp || e.kind == .unicode }
    static let keysOffTarget = "target_not_front: the shared app is not in front; keys would reach another app"
    static let targetChanged = "target_changed: the shared app left the front while typing; stopped and released held keys"
    /// How long drive mode waits for the target to come forward after a click.
    public var frontmostWait: Double = 0.5
    /// Allow asynchronous editors time to confirm a write. A timeout is
    /// inconclusive, so the executor must not insert the same text again.
    public var axTypeSettleTimeout: Double = 0.2
    var axTypeSleep: (useconds_t) -> Void = { usleep($0) }
    /// Bounded read-only recheck window for Finder's File -> Open (⌘O) menu item
    /// after selecting a row from an initially empty selection (G8). Never replays input.
    public var folderMenuSettleTimeout: Double = 0.25
    var folderMenuSettleStepUs: useconds_t = 15_000
    var folderMenuSleep: (useconds_t) -> Void = { usleep($0) }

    public init(mode: InputMode, targetApp: String? = nil, poster: EventPoster? = nil, clock: SessionClock = SessionClock()) {
        self.mode = mode
        self.targetApp = targetApp
        self.poster = poster ?? CGEventPoster()
        self.clock = clock
    }

    public var inputBackend: String {
        switch mode {
        case .background: return "ax+pid"
        case .drive: return "cgevent"
        }
    }

    // MARK: - Target resolution

    public func targetPID(at point: CGPoint?) -> pid_t? {
        targetPID(at: point, waitForLaunch: true)
    }

    /// Only input may wait for a pending Background launch and consume it.
    /// A state report runs on the main thread that updates the running app list.
    func targetPID(at point: CGPoint?, waitForLaunch: Bool) -> pid_t? {
        if let name = targetApp {
            guard let app = Apps.find(name), !app.isTerminated else { return nil }
            let pid = app.processIdentifier
            return pid > 0 ? pid : nil
        }
        if let p = point, let pid = Apps.pidAt(p, excluding: [ownPID]) { return pid > 0 ? pid : nil }
        if let path = launchingPath {
            // A Background `open` of an app still launching: its keys wait for
            // it, and never go to the app used before or the one in front.
            guard waitForLaunch, let pid = waitRunning(path) else { return nil }
            launchingPath = nil
            lastPID = pid
            return pid > 0 ? pid : nil
        }
        // A present but invalid PID must not fall through to the app in front.
        if let last = lastPID { return last > 0 ? last : nil }
        if let app = Apps.frontmost, !app.isTerminated {
            let pid = app.processIdentifier
            if pid > 0, pid != ownPID { return pid }
        }
        return nil
    }

    // MARK: - Execute

    /// Marks the time this executor acts, so nothing it posts can approve
    /// the confirmation pill.
    var injected = InjectedInput.shared
    private var _activePreDispatchCheck: (() -> String?)?
    var activePreDispatchCheck: (() -> String?)? {
        get { stateLock.withLock { _activePreDispatchCheck } }
        set { stateLock.withLock { _activePreDispatchCheck = newValue } }
    }

    public func execute(_ cmd: Command, mapping: Mapping?, directPixels: Bool = false,
                        commandID: String? = nil, afterClick: String? = nil,
                        folder: ElementEntry<AXNode>? = nil, reviewedProcess: ProcessIdentity? = nil,
                        singleWindow: ((ProcessIdentity) -> WindowCheck)? = nil,
                        preDispatchCheck: (() -> String?)? = nil) -> ExecOutcome {
        // Evaluate pre-dispatch fence BEFORE clearing `cancelled`, so a stale command
        // queued before an emergency stop can never overwrite `executor.cancelled = false`.
        let outerCheck = activePreDispatchCheck
        let effectiveCheck = preDispatchCheck ?? outerCheck
        if let veto = effectiveCheck?() {
            return ExecOutcome(ok: false, error: veto, via: "none")
        }
        cancelled = false
        activePreDispatchCheck = effectiveCheck
        defer { activePreDispatchCheck = outerCheck }
        let directory = takeFileRowSelection()
        let (binding, selection): (ClickedField?, SelectedAll?) = stateLock.withLock {
            defer {
                clickedField = nil
                _selectedAll = nil
            }
            return (clickedField, _selectedAll)
        }
        injected.begin()
        defer { injected.end() }
        // Lock, log out and Force Quit chords: never, whatever the mode or the
        // path (AX, pid or HID), including keys held earlier. Where keys go only
        // to the shared app, no system shortcut either. Text typed while cmd or
        // control is held would be shortcuts too.
        if case .holdMouse = cmd, let display = linkedDisplay {
            let current = pointerLocation()
            let p = mode == .drive ? CGPoint(x: current.x, y: current.y) : lastPoint
            guard let p, display.contains(p.x, p.y) else {
                return ExecOutcome(ok: false, error: "off_target_window", via: "none")
            }
        }
        if case .press(let keys) = cmd, let why = Self.refusedChord(held.keys + keys, appOnly: keysStayInApp) {
            return ExecOutcome(ok: false, error: why, via: "none")
        }
        if case .type = cmd, shortcutModifierHeld {
            return ExecOutcome(ok: false, error: Self.modifiedTypeRefused, via: "none")
        }
        if singleWindow != nil {
            guard mode == .background, restrictClicksToTarget, targetApp != nil, linkedDisplay == nil,
                  held.isEmpty, folder == nil, afterClick == nil, !directPixels, case .press(let keys) = cmd,
                  keys.count == 1, ["left", "right", "up", "down"].contains(keys[0]) else {
                return ExecOutcome(ok: false, error: "stale_target", via: "none")
            }
        }
        if folder != nil && !((mode == .background || (mode == .drive && restrictClicksToTarget)) &&
            preferAX && held.isEmpty && !directPixels &&
            commandID == nil && afterClick == nil && targetApp != nil && linkedDisplay == nil && Self.isFolderGesture(cmd)) {
            return ExecOutcome(ok: false, error: "stale_target", via: "none")
        }
        if let afterClick {
            guard case .type(let text) = cmd, mode == .background, preferAX, held.isEmpty,
                  let binding, binding.id == afterClick, binding.target.pid == lastPID,
                  targetAlive(binding.target), matchesLiveOpen(binding.target.pid, commandID: commandID),
                  acceptsLinkedKey(binding.target.pid), clock.ms(since: binding.time) <= 5000,
                  targetApp == nil || (restrictClicksToTarget ? boundTarget() : keyTarget()) == binding.target,
                  let outcome = binding.insert(self, text) else {
                return ExecOutcome(ok: false, error: "focus_unverified", via: "none")
            }
            return outcome
        }
        if cmd.element != nil {  // only executeElement acts on table ids
            return ExecOutcome(ok: false, error: "bad_command: element commands need an element table", via: "none")
        }
        if case .open(let name) = cmd { return open(name, bindLive: commandID != nil) }
        // The picture travels with the wire command; the session calls copyPicture.
        if case .copyRegion = cmd { return copyPicture(nil) }
        var planHeld = held
        let planned: [OSEvent]
        do {
            planned = try EventPlanner.plan(cmd, mapping: mapping, held: &planHeld,
                                            backgroundPixels: mode == .background && directPixels)
        } catch {
            return ExecOutcome(ok: false, error: "no_frame_mapping", via: "none")
        }
        let cursor: CGPoint? = cmd.point.flatMap { p in
            mapping.map { m in let g = m.toGlobal(Double(p.x), Double(p.y)); return CGPoint(x: g.x, y: g.y) }
        }
        if cmd.isShow {  // points and ink: the overlay draws them, in every mode
            return ExecOutcome(ok: true, via: "overlay", postedAt: clock.now(), cursor: cursor)
        }
        if case .wait(let ms) = cmd {
            guard waitCancelable(ms: ms) else {
                return ExecOutcome(ok: false, error: "stale_context", via: "none", planned: planned)
            }
            return ExecOutcome(ok: true, via: "noop", postedAt: clock.now(), planned: planned)
        }
        if let guardCheck = localAXGuard, cmd.isMutating || LocalAXGuard.needsPointerReview(cmd) {
            var reviewPoints: [CGPoint] = []
            if case .holdMouse = cmd {
                let current = pointerLocation()
                let pt = mode == .drive ? CGPoint(x: current.x, y: current.y) : lastPoint
                if let pt { reviewPoints.append(pt) }
            } else {
                if let pt = cursor { reviewPoints.append(pt) }
                if case .drag(_, _, let x2, let y2) = cmd, let m = mapping {
                    let drop = m.toGlobal(Double(x2), Double(y2))
                    reviewPoints.append(CGPoint(x: drop.x, y: drop.y))
                }
            }
            for pt in reviewPoints {
                switch guardCheck.review(point: pt, verb: cmd.verb) {
                case .proceed:
                    continue
                case .cancelled(let reason):
                    return ExecOutcome(ok: false, error: "local_ax_guard_cancelled:\(reason)", via: "none", planned: planned, cursor: cursor)
                case .timedOut:
                    return ExecOutcome(ok: false, error: "local_ax_guard_timeout", via: "none", planned: planned, cursor: cursor)
                }
            }
        }
        switch mode {
        case .drive:
            // Drive retains the physical gesture. Never use the first click
            // of a bound directory request to activate another application.
            var beforeDown: (() -> Bool)?
            if let folder {
                func refuseFolder(_ reason: String) -> ExecOutcome {
                    ExecOutcome(ok: false, error: "off_target_window", via: "none",
                                observed: ["ax_result": reason], cursor: cursor)
                }
                guard let capture = boundTarget(), let cursor, capture.pid != ownPID,
                      frontmostPID() == capture.pid, targetAlive(capture) else {
                    return refuseFolder("target_not_front")
                }
                guard let hit = Self.boundFolderHit(folder, pid: capture.pid, point: cursor),
                      hit.listFocused(), hit.stillMatches(), FolderMenu.modifiersClear() else {
                    return refuseFolder("row_changed")
                }
                guard let window = Self.folderReceiver(cursor, target: capture.pid) else {
                    return refuseFolder("receiver_blocked")
                }
                beforeDown = { [unowned self] in
                    !self.cancelled && self.boundTarget() == capture && self.targetAlive(capture)
                        && hit.stillMatches() && hit.listFocused() && FolderMenu.modifiersClear()
                        && Self.folderReceiver(cursor, target: capture.pid) == window
                        && self.frontmostPID() == capture.pid && !self.cancelled
                }
            }
            // A release without a point (`release_mouse`) always goes through.
            if beforeDown == nil, targetApp != nil, restrictClicksToTarget, planned.contains(where: { $0.kind == .mouseDown || $0.kind == .scroll || ($0.kind == .mouseUp && $0.x != nil) }) {
                // HID events land on the frontmost window under the point:
                // refuse any where that is not the target app's.
                guard let stack = windowStack() else {
                    return ExecOutcome(ok: false, error: "no_target_app", via: "none", planned: planned, cursor: cursor)
                }
                if let off = CaptureSource.offTarget(planned, stack: stack, pointer: pointerLocation()) {
                    let msg = Self.offTarget(app: targetApp ?? "the target app", blocker: off.blocker)
                    var out = ExecOutcome(ok: false, error: msg.error, via: "none", planned: planned, cursor: cursor)
                    out.localNote = msg.localNote
                    return out
                }
            }
            // Private mode: HID keys go to whatever app is in front, and focus
            // can move between the chunks of one long `type`. Each key down
            // and each typed chunk first checks the bound target is still the
            // frontmost app; on a change nothing more is typed and held keys
            // are let go. (Whole-display Drive acts on any app, as before.)
            // Keys go to the shared app's process, not the HID stream, so a
            // panel that takes keyboard focus while the app stays in front
            // (Spotlight, Alfred, the emoji picker) and system shortcuts
            // (screenshots) never get them. Clicks stay HID events.
            var keyGuard: (() -> Bool)?
            var keysTo: PostTarget?
            if targetApp != nil, restrictClicksToTarget {
                if planned.contains(where: { $0.kind == .keyDown || $0.kind == .unicode }) {
                    guard let target = keyTarget() else {
                        releaseAll()  // keys an earlier `hold` line left down
                        return ExecOutcome(ok: false, error: "no_target_app", via: "none", planned: planned, cursor: cursor)
                    }
                    // A click just before may still be bringing it forward: wait
                    // for the first key only, never once anything was typed.
                    guard waitFrontmost(target.pid), targetAlive(target) else {
                        releaseAll()
                        return ExecOutcome(ok: false, error: Self.keysOffTarget, via: "none", planned: planned, cursor: cursor)
                    }
                    let proof: FileRowSelection?
                    if case .press(let keys) = cmd, Self.chordKeys(keys) == ["cmd", "o"] {
                        proof = directory
                    } else { proof = nil }
                    keyGuard = { [unowned self] in
                        self.frontmostPID() == target.pid && self.targetAlive(target)
                            && (proof?.valid(target) ?? true)
                    }
                    keyPID = target.pid
                }
                // A release goes where its key went down.
                keysTo = keyPID.map { .process($0) }
            }
            // Keys posted to the shared app's process are not HID events.
            let via = planned.isEmpty ? "noop"
                : keysTo != nil && planned.allSatisfy({ Self.isKey($0) || $0.kind == .sleep }) ? "pid-events" : "hid-events"
            let sentBefore = postedCount
            var t = clock.now()
            do {
                t = try postAll(planned, to: .system, keysTo: keysTo, beforeKey: keyGuard, beforeDown: beforeDown) ?? t
            } catch is TargetLeftFront {
                if beforeDown != nil {
                    return ExecOutcome(ok: false, error: "press_unverified", via: "hid-events",
                                       postedAt: t, observed: ["ax_result": "receiver_changed",
                                                               "posted": String(postedCount - sentBefore)],
                                       planned: planned, cursor: cursor)
                }
                // Keys stop only on the pid path, so what went out went to the pid.
                return ExecOutcome(ok: false, error: Self.targetChanged, via: keysTo != nil ? "pid-events" : "hid-events",
                                   postedAt: t, planned: planned, cursor: cursor)
            } catch {
                return postingFailure(error, since: sentBefore, via: via, at: t, planned: planned, cursor: cursor)
            }
            var observed: [String: String] = [:]
            if beforeDown != nil { observed = ["front": "1", "posted": String(postedCount - sentBefore)] }
            if commandID != nil, cmd.verb == "click" || cmd.verb == "double",
               let down = planned.first(where: { $0.kind == .mouseDown }), let x = down.x, let y = down.y {
                observed = ["screen_x": String(x), "screen_y": String(y)]
            }
            return ExecOutcome(ok: true, via: via, postedAt: t, observed: observed, planned: planned, cursor: cursor)
        case .background:
            return background(cmd, planned: planned, planHeld: planHeld, cursor: cursor, selection: selection,
                              directPixels: directPixels && cursor != nil, commandID: commandID, directory: directory,
                              folder: folder, reviewedProcess: reviewedProcess, singleWindow: singleWindow)
        }
    }

    /// Any event that left the process rules out a zero-delivery refusal,
    /// including cancellation and errors that occur between two events.
    private func postingFailure(_ error: Error, since start: Int, via: String, at time: Double,
                                planned: [OSEvent], cursor: CGPoint?, observed: [String: String] = [:],
                                targetError: String = "stale_target") -> ExecOutcome {
        let reason: String
        switch error {
        case let veto as FinalReviewVetoed: reason = veto.error
        case let refused as RefusedKeys: reason = refused.message
        case is TargetLeftFront: reason = targetError
        case is CancellationError: reason = "stale_context"
        default: reason = String(describing: error)
        }
        guard postedCount > start else {
            return ExecOutcome(ok: false, error: reason, via: "none", planned: planned, cursor: cursor)
        }
        var receipt = observed
        receipt["posted"] = String(postedCount - start)
        return ExecOutcome(ok: false, error: reason, via: via, postedAt: time, observed: receipt,
                           planned: planned, cursor: cursor)
    }

    /// Sleeps up to `ms` milliseconds in small 20 ms slices while polling `cancelled`
    /// so `halt()` is never blocked behind a long `.wait(ms)` command.
    @discardableResult
    func waitCancelable(ms: Int) -> Bool {
        var remaining = max(0, ms)
        let stepMs = 20
        while remaining > 0 {
            if cancelled { return false }
            let slice = min(stepMs, remaining)
            usleep(useconds_t(slice) * 1000)
            remaining -= slice
        }
        return !cancelled
    }

    /// `beforeKey`: checked before each key down and unicode chunk; false
    /// stops the batch (held keys are released) with `TargetLeftFront`.
    /// `keysTo`: where key and unicode events go instead of `target`
    /// (Private Drive: the shared app's pid).
    /// Returns the drop timestamp for drags. A frame showing motion while
    /// the button is still down cannot show the result of the drop.
    @discardableResult
    func postAll(_ evs: [OSEvent], to target: PostTarget, keysTo: PostTarget? = nil,
                 beforeKey: (() -> Bool)? = nil, beforeDown: (() -> Bool)? = nil) throws -> Double? {
        var droppedAt: Double?
        var prevKind: OSEvent.Kind?
        do {
            for e in evs {
                // Let the receiver process the first up before the second
                // down. Cancellation during this gap must suppress that down.
                if case .process = target, e.kind == .mouseDown, e.clickState > 1 {
                    guard waitCancelable(ms: 40) else { throw CancellationError() }
                }
                // Pace consecutive 20-unit UTF-16 chunks slightly so Electron/Chromium
                // and IME queues do not drop or reorder long typed strings.
                if e.kind == .unicode, prevKind == .unicode {
                    usleep(4_000)
                }
                prevKind = e.kind
                if cancelled { throw CancellationError() }
                if linkedDisplay != nil, e.kind == .keyDown || e.kind == .unicode {
                    let pid: pid_t?
                    switch keysTo ?? target {
                    case .system: pid = frontmostPID()
                    case .process(let id): pid = id
                    }
                    guard acceptsLinkedKey(pid) else { throw TargetLeftFront() }
                }
                if let beforeDown, e.kind == .mouseDown, !beforeDown() { throw TargetLeftFront() }
                if let beforeKey, e.kind == .keyDown || e.kind == .unicode, !beforeKey() { throw TargetLeftFront() }
                // Lock, log out and Force Quit chords reach loginwindow even when
                // posted to one process: never, in any acting mode, however the
                // keys were held. Nor system shortcuts where keys stay in the
                // app, nor text while cmd or control is down.
                if e.kind == .keyDown, let key = e.key, let why = Self.refusedChord(held.keys + [key], appOnly: keysStayInApp) {
                    throw RefusedKeys(message: why)
                }
                if e.kind == .unicode, shortcutModifierHeld || e.flags & Self.shortcutFlags != 0 {
                    throw RefusedKeys(message: Self.modifiedTypeRefused)
                }
                // Window, focus and AX checks can block. Fence after these
                // reads, including cancellation that arrived during a read.
                if let veto = activePreDispatchCheck?() { throw FinalReviewVetoed(error: veto) }
                if e.kind == .sleep {
                    if poster is CGEventPoster {
                        guard waitCancelable(ms: e.ms) else { throw CancellationError() }
                    } else {
                        if cancelled { throw CancellationError() }
                        try poster.post(e, to: target)
                    }
                    continue
                }
                // Atomically check `cancelled`, post the OS event, and register held state
                // under `postLock` so `cancel()` + `releaseAll()` after a halt() timeout
                // can never race a late `keyDown`/`mouseDown` and leave a stuck key.
                try postLock.withLock {
                    if stateLock.withLock({ _cancelled }) { throw CancellationError() }
                    if e.kind == .mouseUp, evs.contains(where: { $0.kind == .mouseDrag }) {
                        droppedAt = clock.now()
                    }
                    try poster.post(e, to: Self.isKey(e) ? keysTo ?? target : target)
                    let at = e.x.flatMap { x in e.y.map { CGPoint(x: x, y: $0) } }
                    stateLock.withLock {
                        _postedCount += 1
                        // Track only events actually posted, including partial chords and drags.
                        switch e.kind {
                        case .keyDown:
                            if let key = e.key, !_held.keys.contains(key) { _held.keys.append(key) }
                        case .keyUp: _held.keys.removeAll { $0 == e.key }
                        case .mouseDown:
                            _held.button = e.button
                            _pressedAt = at ?? _lastPoint  // `hold mouse` goes down where the last move left the pointer
                        case .mouseUp:
                            _held.button = nil
                            _pressedAt = nil
                        default: break
                        }
                        if let at { _lastPoint = at }
                    }
                }
            }
            return droppedAt
        } catch {
            releaseAll()
            throw error
        }
    }

    // AX writes to our own UI can call AppKit on the input queue. Stop
    // waits for that queue, so it cannot synchronously dispatch to main.
    private func refuseOwnInput(_ planned: [OSEvent], cursor: CGPoint? = nil) -> ExecOutcome {
        if !held.isEmpty && lastPID != ownPID {
            releaseAll()
            return ExecOutcome(ok: false, error: "target_changed", via: "none", planned: planned, cursor: cursor)
        }
        let why = tr("StarDive 无法操作自己的控件。请手动打开设置。",
                     "StarDive cannot operate its own controls. Open Settings manually.")
        return ExecOutcome(ok: false, error: "bad_command: " + why, via: "none", planned: planned, cursor: cursor)
    }

    func background(_ cmd: Command, planned: [OSEvent], planHeld: HeldState, cursor: CGPoint?, selection: SelectedAll?,
                    directPixels: Bool, commandID: String? = nil, directory: FileRowSelection? = nil,
                    folder: ElementEntry<AXNode>? = nil, reviewedProcess: ProcessIdentity? = nil,
                    singleWindow: ((ProcessIdentity) -> WindowCheck)? = nil) -> ExecOutcome {
        func fail(_ why: String) -> ExecOutcome { ExecOutcome(ok: false, error: why, via: "none", planned: planned, cursor: cursor) }

        switch cmd {
        case .say, .done, .note, .taskAdd, .taskActivate, .taskDone:
            return ExecOutcome(ok: true, via: "noop", postedAt: clock.now(), planned: planned)
        case .wait(let ms):
            guard waitCancelable(ms: ms) else {
                return ExecOutcome(ok: false, error: "stale_context", via: "none", planned: planned)
            }
            return ExecOutcome(ok: true, via: "noop", postedAt: clock.now(), planned: planned)
        case .inspect:
            guard let p = cursor, let pid = targetPID(at: p) else { return fail("no_target_app") }
            let node = AXNode.application(pid: pid).element(at: p)
            return ExecOutcome(ok: true, via: "ax-read", postedAt: clock.now(), observed: node?.summary ?? [:], planned: planned, cursor: cursor)
        default:
            break
        }

        let pid: pid_t
        var capture: ProcessIdentity?
        var reviewedProcess = reviewedProcess
        if let reviewedProcess {
            guard let cursor, clickProcess(at: cursor) == reviewedProcess else { return fail("stale_target") }
            pid = reviewedProcess.pid
            capture = reviewedProcess
        } else if singleWindow != nil {
            guard let target = boundTarget(), targetAlive(target) else { return fail("stale_target") }
            pid = target.pid
            capture = target
        } else if let cursor, commandID != nil, stateLock.withLock({ openedLive != nil }) {
            // Never fall back to the last keyboard target for a covered or empty point.
            guard let owner = clickProcess(at: cursor) else { return fail("opened_app_not_at_target") }
            pid = owner.pid
            capture = owner
            reviewedProcess = owner
        } else if directPixels, let cursor {
            // A background pixel belongs to this capture, never the last app
            // used for keyboard input or an AX ancestor of the point.
            if targetApp != nil {
                let target = restrictClicksToTarget ? boundTarget() : keyTarget()
                guard let target, target.pid != ownPID, targetAlive(target) else { return fail("stale_target") }
                pid = target.pid
                capture = target
            } else {
                guard let owner = Apps.pidAt(cursor, excluding: [ownPID]) else { return fail("no_target_app") }
                pid = owner
                guard let instance = ProcessIdentity.of(owner) else { return fail("stale_target") }
                capture = instance
            }
        } else {
            guard let target = targetPID(at: cursor) else { return fail("no_target_app") }
            if let bound = boundTarget() {
                guard target == bound.pid, targetAlive(bound) else { return fail("stale_target") }
                capture = bound
            }
            pid = target
        }
        if pid == ownPID { return refuseOwnInput(planned, cursor: cursor) }
        if !matchesLiveOpen(pid, commandID: commandID) {
            return fail("opened_app_not_at_target")
        }
        if !held.isEmpty && lastPID != pid {
            releaseAll()
            return fail("target_changed")
        }
        lastPID = pid
        launchingPath = nil  // a click on another app names where keys go now
        if linkedDisplay != nil, planned.contains(where: { $0.kind == .keyDown || $0.kind == .unicode }),
           !acceptsLinkedKey(pid) {
            releaseAll()
            return fail("off_target_window")
        }
        if let selection, case .type(let text) = cmd {
            return replaceSelection(selection, text: text, pid: pid, requested: nil, planned: planned)
        }
        if let folder {
            guard let capture, let cursor, let hit = Self.boundFolderHit(folder, pid: pid, point: cursor)
            else { return fail("stale_target") }
            return openFolder(hit, at: cursor, target: capture) { FolderMenu.lookup(pid) }
        }
        lazy var app = AXNode.application(pid: pid)
        var textTarget: ClickedField?

        switch cmd {
        // A double click is a gesture. AXOpen can change selection and
        // return an error both when it opens and when it does nothing.
        case .click(_, _, .left, 1) where preferAX && held.isEmpty:
            guard let p = cursor else { return fail("no_frame_mapping") }
            if directPixels || reviewedProcess != nil, let capture {
                let hit = pixelHit(capture.pid, p)
                if let out = axPixelClick(hit, at: p, target: capture, planned: planned) { return out }
                if let insert = hit?.insert, let id = commandID, !id.isEmpty {
                    textTarget = ClickedField(id: id, target: capture, time: clock.now(), insert: insert)
                }
            } else if targetApp != nil, let capture, let hit = Self.fileRowHit(pid: pid, point: p) {
                return selectFileRow(hit, at: p, target: capture, planned: planned)
            } else if let hit = app.elementOrDeepest(at: p),
                      let out = axClick(hit, planned: planned, cursor: p) {
                return out
            }
        case .type(let text) where preferAX:
            if let out = axType(text, app: app, planned: planned) { return out }
        case .press(let keys) where preferAX && Self.isSelectAll(keys, held: planHeld):
            if let node = app.focused, node.pid == pid, node.isText, !node.isSecure {
                guard let process = ProcessIdentity.of(pid) else { return fail("stale_target") }
                return selectAll(field: AXTextField(node), pid: pid, planned: planned) { requested in
                    guard ProcessIdentity.stillBound(process, current: ProcessIdentity.of(pid)),
                          let focused = app.focused, focused.pid == pid, CFEqual(focused.element, node.element),
                          focused.isText, !focused.isSecure, focused.enabled else { return false }
                    return requested.map { CFEqual($0.element, focused.element) } ?? true
                }
            }
        case .press(let keys) where preferAX && keys.count == 1:
            if let out = axPress(keys[0], app: app, planned: planned) { return out }
        default:
            break
        }

        // AX discovery can take time. Revalidate before posting the fallback.
        if cancelled || capture.map({ !targetAlive($0) }) == true { return fail("stale_target") }
        if let reviewedProcess {
            guard let cursor, clickProcess(at: cursor) == reviewedProcess else { return fail("stale_target") }
        } else if !directPixels, let capture, boundTarget() != capture { return fail("stale_target") }
        guard matchesLiveOpen(pid, commandID: commandID) else { return fail("opened_app_not_at_target") }
        var beforeKey: (() -> Bool)?
        if let directory, case .press(let keys) = cmd, Self.chordKeys(keys) == ["cmd", "o"] {
            guard let capture, planHeld.isEmpty, commandID == nil else { return fail("selection_unverified") }
            beforeKey = { directory.valid(capture) }
        }
        // Direct pixel receipts stay scoped to the bound process. Only
        // planned input needs the additional dispatch diagnostics.
        var observed = ["pid": String(pid)]
        if !directPixels && reviewedProcess == nil && singleWindow == nil { observed["front"] = frontmostPID() == pid ? "1" : "0" }
        let sentBefore = postedCount
        var t = clock.now()
        var windowCheck = WindowCheck.denied
        if let singleWindow {
            guard let capture else { return fail("stale_target") }
            beforeKey = { [unowned self] in
                let check = singleWindow(capture)
                guard boundTarget() == capture, targetAlive(capture), !cancelled else { return false }
                windowCheck = check
                t = clock.now()
                return check == .ready
            }
        }
        do {
            t = try postAll(planned, to: .process(pid), beforeKey: beforeKey) ?? t
        } catch {
            if error is TargetLeftFront, singleWindow != nil {
                // Only a bare arrow can reach this check, before its first OS event.
                return fail(windowCheck == .advanced && postedCount == sentBefore && !cancelled
                            ? "strategy_frame_advanced" : "stale_target")
            }
            return postingFailure(error, since: sentBefore, via: "pid-events", at: t,
                                  planned: planned, cursor: cursor, observed: observed,
                                  targetError: beforeKey == nil ? "off_target_window" : "selection_unverified")
        }
        if !directPixels { observed["posted"] = String(postedCount - sentBefore) }
        if let textTarget, stateLock.withLock({ () -> Bool in
            guard !_cancelled else { return false }
            clickedField = textTarget
            return true
        }) { observed["text_target"] = "bound" }
        if !directPixels, reviewedProcess == nil, singleWindow == nil, let f = app.focused {
            observed.merge(f.summary.mapValues { $0 }, uniquingKeysWith: { a, _ in a })
        }
        return ExecOutcome(ok: true, via: planned.isEmpty ? "noop" : "pid-events", postedAt: t, observed: observed, planned: planned, cursor: cursor)
    }

    /// One shot. Never send an AX handle, window title or text value across the wire.
    private struct ClickedField {
        let id: String
        let target: ProcessIdentity
        let time: Double
        let insert: (Executor, String) -> ExecOutcome?
    }
    private var clickedField: ClickedField?
    private var fileRowSelection: FileRowSelection?

    func bindFileRowSelection(_ proof: FileRowSelection) -> Bool {
        stateLock.withLock {
            guard !_cancelled else { return false }
            fileRowSelection = proof
            return true
        }
    }

    func takeFileRowSelection() -> FileRowSelection? {
        stateLock.withLock {
            defer { fileRowSelection = nil }
            return fileRowSelection
        }
    }

    struct PixelHit {
        let pid: pid_t
        let frame: CGRect?
        let enabled: Bool
        var insert: ((Executor, String) -> ExecOutcome?)? = nil
        let press: (() -> AXError)?
    }

    /// Pure resolution for `pixelHit`: presses a pressable control at the exact
    /// hit or up to 2 levels above a passive `AXStaticText`/`AXImage` leaf whose
    /// enclosing bounds contain `point`. Returns `nil` for plain text, containers,
    /// or canvas so those fall through to exact coordinate events.
    static func resolvePixelHitChain(
        pid: pid_t,
        point: CGPoint,
        chain: [AXClickCandidate]
    ) -> PixelHit? {
        for (depth, node) in chain.prefix(3).enumerated() {
            if node.pid != pid {
                return depth == 0 ? PixelHit(pid: node.pid, frame: nil, enabled: false, press: nil) : nil
            }
            if AXNode.pressRoles.contains(node.role), node.canPress() {
                let frame = node.frame()
                if depth > 0, frame?.contains(point) != true { return nil }
                return PixelHit(pid: node.pid, frame: frame, enabled: node.enabled(), press: node.press)
            }
            guard Self.passiveLeafRoles.contains(node.role) else { return nil }
        }
        return nil
    }

    var pixelHit: (pid_t, CGPoint) -> PixelHit? = { pid, point in
        let app = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(app.element, 0.1)
        guard let hit = app.element(at: point) else { return nil }
        let owner = hit.pid
        guard owner == pid else { return PixelHit(pid: owner, frame: nil, enabled: false, press: nil) }
        AXUIElementSetMessagingTimeout(hit.element, 0.1)
        let attrs = hit.attributes([kAXRoleAttribute, kAXPositionAttribute, kAXSizeAttribute, kAXEnabledAttribute])
        guard let role = attrs.string(kAXRoleAttribute) else { return nil }
        if AXNode.textRoles.contains(role), !hit.isSecure, let window = hit.node(kAXWindowAttribute) {
            return PixelHit(pid: owner, frame: attrs.frame, enabled: attrs.enabled, insert: { executor, text in
                guard !executor.cancelled, hit.pid == owner, !hit.isSecure, hit.enabled,
                      hit.frame?.contains(point) == true, let current = hit.node(kAXWindowAttribute),
                      CFEqual(current.element, window.element),
                      let atPoint = app.element(at: point), CFEqual(atPoint.element, hit.element) else { return nil }
                return executor.axType(text, app: app, planned: [], expected: hit, bound: true)
            }, press: nil)
        }
        var chain: [AXClickCandidate] = [
            AXClickCandidate(
                pid: owner,
                role: role,
                frame: { attrs.frame },
                enabled: { attrs.enabled },
                canPress: { hit.actions.contains(kAXPressAction) },
                summary: { [:] },
                press: { AXUIElementPerformAction(hit.element, kAXPressAction as CFString) }
            )
        ]
        if Executor.passiveLeafRoles.contains(role) {
            var parent = hit.parent
            for _ in 0..<2 {
                guard let n = parent else { break }
                AXUIElementSetMessagingTimeout(n.element, 0.1)
                let pAttrs = n.attributes([kAXRoleAttribute, kAXPositionAttribute, kAXSizeAttribute, kAXEnabledAttribute])
                guard let pRole = pAttrs.string(kAXRoleAttribute) else { break }
                chain.append(AXClickCandidate(
                    pid: n.pid,
                    role: pRole,
                    frame: { pAttrs.frame },
                    enabled: { pAttrs.enabled },
                    canPress: { n.actions.contains(kAXPressAction) },
                    summary: { [:] },
                    press: { AXUIElementPerformAction(n.element, kAXPressAction as CFString) }
                ))
                guard Executor.passiveLeafRoles.contains(pRole) else { break }
                parent = n.parent
            }
        }
        return Executor.resolvePixelHitChain(pid: pid, point: point, chain: chain)
    }

    /// A live frame identifies an exact point. Never walk up to an ancestor
    /// or replace caret placement with field focus. Only nil permits fallback.
    private func axPixelClick(_ hit: PixelHit?, at point: CGPoint, target: ProcessIdentity, planned: [OSEvent]) -> ExecOutcome? {
        guard let hit else { return nil }
        guard hit.pid == target.pid, targetAlive(target), !cancelled, hit.frame?.contains(point) == true else {
            return ExecOutcome(ok: false, error: "stale_target", via: "none", planned: planned, cursor: point)
        }
        guard hit.enabled else { return ExecOutcome(ok: false, error: "element_disabled", via: "none") }
        guard let press = hit.press else { return nil }
        if let veto = activePreDispatchCheck?() {
            return ExecOutcome(ok: false, error: veto, via: "none", planned: planned, cursor: point)
        }
        let t = clock.now()
        let result = press()
        if result == .actionUnsupported { return nil }
        return ExecOutcome(ok: result == .success, error: result == .success ? nil : "press_unverified",
                           via: "ax-press", postedAt: t, observed: ["pid": String(target.pid)],
                           planned: planned, cursor: point)
    }

    /// Passive leaf content inside a button/link/menu item whose hit may safely
    /// resolve to its enclosing pressable control when its bounds match `cursor`.
    static let passiveLeafRoles: Set<String> = ["AXStaticText", "AXImage"]

    struct AXClickCandidate {
        let pid: pid_t
        let role: String
        let frame: () -> CGRect?
        let enabled: () -> Bool
        let canPress: () -> Bool
        let summary: () -> [String: String]
        let press: () -> AXError
    }

    /// Press a button-like element only when the hit itself (or the immediate
    /// pressable parent of a passive text/image leaf) contains `cursor`. Never
    /// replace a coordinate click with `AXFocus` on a text field or walk past
    /// containers to an unrelated ancestor: caret placement, click-triggered
    /// search popovers, and canvas clicks fall through to exact coordinate events.
    func axClick(_ hit: AXNode, planned: [OSEvent], cursor: CGPoint) -> ExecOutcome? {
        var chain: [AXClickCandidate] = []
        var node: AXNode? = hit
        for _ in 0..<3 {
            guard let n = node else { break }
            let pid = n.pid
            if pid == ownPID { return refuseOwnInput(planned, cursor: cursor) }
            let role = n.role
            chain.append(AXClickCandidate(
                pid: pid,
                role: role,
                frame: { n.frame },
                enabled: { n.enabled },
                canPress: { n.actions.contains(kAXPressAction) },
                summary: { n.summary },
                press: { AXUIElementPerformAction(n.element, kAXPressAction as CFString) }
            ))
            guard Self.passiveLeafRoles.contains(role) else { break }
            node = n.parent
        }
        return resolveAXClick(chain, planned: planned, cursor: cursor)
    }

    func resolveAXClick(_ chain: [AXClickCandidate], planned: [OSEvent], cursor: CGPoint) -> ExecOutcome? {
        for n in chain {
            if n.pid == ownPID { return refuseOwnInput(planned, cursor: cursor) }
            guard n.pid == lastPID, !cancelled else {
                return ExecOutcome(ok: false, error: "stale_target", via: "none", planned: planned, cursor: cursor)
            }
            if AXNode.pressRoles.contains(n.role), n.canPress() {
                guard n.frame()?.contains(cursor) == true else { return nil }
                guard n.enabled() else { return ExecOutcome(ok: false, error: "element_disabled", via: "none") }
                if let veto = activePreDispatchCheck?() {
                    return ExecOutcome(ok: false, error: veto, via: "none", planned: planned, cursor: cursor)
                }
                let t = clock.now()
                let result = n.press()
                if result == .actionUnsupported { return nil }
                return ExecOutcome(ok: result == .success, error: result == .success ? nil : "press_unverified",
                                   via: "ax-press", postedAt: t, observed: n.summary(),
                                   planned: planned, cursor: cursor)
            }
            guard Self.passiveLeafRoles.contains(n.role) else { break }
        }
        return nil
    }

    /// Testable seam for `axType`: wraps the AX attributes of one focused text field.
    struct AXTextField {
        var isSecure: Bool
        var readValue: () -> String?
        var isSettable: (String) -> Bool
        var set: (String, String) -> Bool
        var summary: () -> [String: String]
        var readRange: () -> NSRange? = { nil }
        var setRange: (NSRange) -> Bool = { _ in false }

        init(_ node: AXNode) {
            isSecure = node.isSecure
            readValue = { node.value }
            isSettable = { node.isSettable($0) }
            set = { node.set($0, $1 as CFString) }
            summary = { node.summary }
            readRange = {
                guard let raw = node.attr(kAXSelectedTextRangeAttribute), CFGetTypeID(raw) == AXValueGetTypeID() else { return nil }
                var r = CFRange()
                guard AXValueGetValue(raw as! AXValue, .cfRange, &r) else { return nil }
                return NSRange(location: r.location, length: r.length)
            }
            setRange = { range in
                var r = CFRange(location: range.location, length: range.length)
                guard let value = AXValueCreate(.cfRange, &r) else { return false }
                return node.set(kAXSelectedTextRangeAttribute, value)
            }
        }

        init(isSecure: Bool = false, readValue: @escaping () -> String?, isSettable: @escaping (String) -> Bool,
             set: @escaping (String, String) -> Bool, summary: @escaping () -> [String: String] = { ["role": "AXTextArea"] })
        {
            self.isSecure = isSecure
            self.readValue = readValue
            self.isSettable = isSettable
            self.set = set
            self.summary = summary
        }
    }

    struct SelectedAll {
        let pid: pid_t
        let field: AXTextField
        let matchesFocus: (AXNode?) -> Bool
        let range: NSRange
        let valueHash: Int  // detect edits without retaining the field's text
    }

    static func isSelectAll(_ keys: [String], held: HeldState) -> Bool {
        held.isEmpty && keys.count == 2 && keys.contains("a") && (keys.contains("cmd") || keys.contains("rightcmd"))
    }

    /// A background app can ignore posted shortcuts. Verify the selection
    /// in the field before acknowledging Cmd+A.
    func selectAll(field: AXTextField, pid: pid_t, planned: [OSEvent], matchesFocus: @escaping (AXNode?) -> Bool) -> ExecOutcome {
        selectedAll = nil
        let t = clock.now()
        guard !field.isSecure, matchesFocus(nil), let value = field.readValue() else {
            return ExecOutcome(ok: false, error: "stale_target", via: "none")
        }
        let range = NSRange(location: 0, length: value.utf16.count)
        guard field.isSettable(kAXSelectedTextRangeAttribute) else {
            return ExecOutcome(ok: false, error: "selection_unverified", via: "none")
        }
        if let veto = activePreDispatchCheck?() { return ExecOutcome(ok: false, error: veto, via: "none") }
        guard !cancelled else { return ExecOutcome(ok: false, error: "stale_target", via: "none") }
        guard field.setRange(range), field.readRange() == range, !cancelled else {
            return ExecOutcome(ok: false, error: "selection_unverified", via: "ax-select-all", postedAt: t)
        }
        let newSelection = SelectedAll(pid: pid, field: field, matchesFocus: matchesFocus, range: range, valueHash: value.hashValue)
        let kept = stateLock.withLock { () -> Bool in
            guard !_cancelled else { return false }
            _selectedAll = newSelection
            return true
        }
        guard kept else { return ExecOutcome(ok: false, error: "stale_target", via: "ax-select-all", postedAt: t) }
        return ExecOutcome(ok: true, via: "ax-select-all", postedAt: t, planned: planned)
    }

    /// Refocusing can collapse the selection. Replace in place and check the
    /// whole result, even when the original text already matched.
    func replaceSelection(_ selection: SelectedAll, text: String, pid: pid_t, requested: AXNode?, planned: [OSEvent]) -> ExecOutcome {
        let field = selection.field
        guard mode == .background, preferAX, held.isEmpty, selection.pid == pid, selection.matchesFocus(requested),
              let value = field.readValue(), value.utf16.count == selection.range.length,
              value.hashValue == selection.valueHash, field.readRange() == selection.range else {
            return ExecOutcome(ok: false, error: "stale_target", via: "none")
        }
        let t = clock.now()
        let expected = Self.normalizeAXText(text)
        // WebKit can accept AXSelectedText without editing the field.
        // The verified selection spans the whole value. Write it once.
        guard let attribute = [kAXValueAttribute, kAXSelectedTextAttribute].first(where: field.isSettable) else {
            return ExecOutcome(ok: false, error: "replacement_unverified", via: "none")
        }
        if let veto = activePreDispatchCheck?() { return ExecOutcome(ok: false, error: veto, via: "none") }
        guard !cancelled else { return ExecOutcome(ok: false, error: "stale_target", via: "none") }
        let via = attribute == kAXSelectedTextAttribute ? "ax-insert" : "ax-value"
        guard field.set(attribute, text), waitForAXValue(field, matching: { Self.normalizeAXText($0) == expected }) != nil else {
            // An ambiguous write must never be retried as an append.
            return ExecOutcome(ok: false, error: "replacement_unverified", via: via, postedAt: t)
        }
        return ExecOutcome(ok: true, via: via, postedAt: t, observed: field.summary(), planned: planned)
    }

    static func normalizeAXText(_ s: String) -> String {
        s.replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
            .replacingOccurrences(of: "\u{00A0}", with: " ")
    }

    static func occurrenceCount(of needle: String, in haystack: String) -> Int {
        guard !needle.isEmpty else { return 0 }
        var count = 0
        var start = haystack.startIndex
        while let range = haystack.range(of: needle, range: start..<haystack.endIndex) {
            count += 1
            start = range.upperBound
        }
        return count
    }

    /// True when `after` reflects inserting `text` into `before`, allowing
    /// editor normalization (e.g. Electron/Chromium `contenteditable` reporting
    /// `"\n"` when empty and `text + "\n"` after insert, or NBSP spaces).
    static func didAXInsert(_ text: String, before: String, after: String, requireCountIncrease: Bool) -> Bool {
        let normText = normalizeAXText(text)
        guard !normText.isEmpty else { return false }
        let normBefore = normalizeAXText(before)
        let normAfter = normalizeAXText(after)
        guard normAfter != normBefore, normAfter.contains(normText) else { return false }
        if requireCountIncrease && normBefore.contains(normText) {
            return occurrenceCount(of: normText, in: normAfter) > occurrenceCount(of: normText, in: normBefore)
        }
        return true
    }

    func waitForAXInsert(_ text: String, before: String, field: AXTextField, requireCountIncrease: Bool) -> String? {
        waitForAXValue(field) { Self.didAXInsert(text, before: before, after: $0, requireCountIncrease: requireCountIncrease) }
    }

    func waitForAXValue(_ field: AXTextField, matching accept: (String) -> Bool) -> String? {
        let stepUs: useconds_t = 10_000  // 10 ms
        let maxPolls = max(0, Int((axTypeSettleTimeout * 1000 / 10).rounded()))
        for attempt in 0...maxPolls {
            if cancelled { return nil }
            if let after = field.readValue(), accept(after) { return after }
            if attempt < maxPolls { axTypeSleep(stepUs) }
        }
        return nil
    }

    /// Insert text into the focused text element of the app.
    func axType(_ text: String, app: AXNode, planned: [OSEvent], expected: AXNode? = nil, bound: Bool = false) -> ExecOutcome? {
        let focus = app.focused
        if let expected, focus.map({ CFEqual($0.element, expected.element) }) != true {
            return ExecOutcome(ok: false, error: "focus_unverified", via: "none")
        }
        guard let node = focus else { return nil }
        guard node.pid == app.pid else { return ExecOutcome(ok: false, error: "stale_target", via: "none") }
        guard node.isText else { return nil }
        guard node.enabled else { return ExecOutcome(ok: false, error: "element_disabled", via: "none") }
        return axType(text, field: AXTextField(node), planned: planned, bound: bound)
    }

    func axType(_ text: String, field: AXTextField, planned: [OSEvent], bound: Bool = false) -> ExecOutcome? {
        guard !text.isEmpty else { return nil }
        let original = field.isSecure ? nil : field.readValue()
        let attribute: String
        let value: String
        var expected: String?
        if field.isSettable(kAXSelectedTextAttribute) {
            attribute = kAXSelectedTextAttribute
            value = text
            if bound, let original {
                // AX ranges use UTF-16 offsets. A substring that was already
                // elsewhere in the draft cannot prove this particular edit.
                if let range = field.readRange() {
                    let count = original.utf16.count
                    guard (0...count).contains(range.location), (0...(count - range.location)).contains(range.length),
                          let selection = Range(range, in: original),
                          selection.lowerBound.samePosition(in: original) != nil,
                          selection.upperBound.samePosition(in: original) != nil else { return nil }
                    expected = original.replacingCharacters(in: selection, with: text)
                } else {
                    expected = original == "\n" || original == "\r\n" ? text : original + text
                }
            }
        } else if let original, field.isSettable(kAXValueAttribute) {
            // An append cannot stand in for typing over a selection or in the middle of a draft.
            if let range = field.readRange(), range.length != 0 || range.location != original.utf16.count {
                return nil
            }
            // Chromium reports an empty editable block as a lone newline.
            attribute = kAXValueAttribute
            let empty = (original == "\n" || original == "\r\n") && !text.hasPrefix("\n")
            value = empty ? text : original + text
            if bound { expected = value }
        } else {
            return nil  // No AX write attempted. Process key events are still safe.
        }
        guard !bound || expected != nil else { return nil }
        if let veto = activePreDispatchCheck?() {
            return ExecOutcome(ok: false, error: veto, via: "none")
        }
        guard !cancelled else { return ExecOutcome(ok: false, error: "stale_target", via: "none") }
        let t = clock.now()
        let append = attribute == kAXValueAttribute
        let via = append ? "ax-value" : "ax-insert"
        let unverified = ExecOutcome(ok: false, error: "insertion_unverified", via: via, postedAt: t, planned: planned)
        guard field.set(attribute, value) else { return unverified }
        if let original, let expected {
            let before = Self.normalizeAXText(original)
            let edit = Self.normalizeAXText(expected)
            let matched = waitForAXValue(field) { after in
                let result = Self.normalizeAXText(after)
                return result != before && (result == edit ||
                    ((before.isEmpty || before == "\n") && result == edit + "\n"))
            }
            guard matched != nil else { return unverified }
            return ExecOutcome(ok: true, via: via, postedAt: t,
                               observed: ["ax_result": "insertion_verified"], planned: planned)
        }
        if field.isSecure {
            return ExecOutcome(ok: true, via: via, postedAt: t, observed: field.summary(), planned: planned)
        }
        // Without the original value, a match could be text that was already there.
        guard let original,
              let after = waitForAXInsert(text, before: original, field: field, requireCountIncrease: append)
        else { return unverified }
        var obs = field.summary()
        obs["value"] = String(after.prefix(200))
        return ExecOutcome(ok: true, via: via, postedAt: t, observed: obs, planned: planned)
    }

    /// Return confirms and Escape cancels the focused element when it supports it.
    func axPress(_ key: String, app: AXNode, planned: [OSEvent]) -> ExecOutcome? {
        let action: String
        switch key {
        case "return": action = kAXConfirmAction
        case "escape": action = kAXCancelAction
        default: return nil
        }
        guard let f = app.focused else { return nil }
        if f.pid == ownPID { return refuseOwnInput(planned) }
        guard f.actions.contains(action) else { return nil }
        if let veto = activePreDispatchCheck?() {
            return ExecOutcome(ok: false, error: veto, via: "none", planned: planned)
        }
        let t = clock.now()
        guard f.pid == app.pid, !cancelled else { return ExecOutcome(ok: false, error: "stale_target", via: "none") }
        guard f.perform(action) else {
            return ExecOutcome(ok: false, error: "press_unverified", via: "ax-confirm", postedAt: t, planned: planned)
        }
        return ExecOutcome(ok: true, via: "ax-confirm", postedAt: t, observed: f.summary, planned: planned)
    }

    // MARK: - open "name"

    /// Name -> app or folder on this Mac (OpenTarget), else a running app by
    /// name or bundle id. Replaceable in tests.
    public var resolveOpen: (String) -> OpenTarget? = { name in
        let fm = FileManager.default
        let isFolder: (String) -> Bool = { p in
            var dir: ObjCBool = false
            return fm.fileExists(atPath: p, isDirectory: &dir) && dir.boolValue && !NSWorkspace.shared.isFilePackage(atPath: p)
        }
        if let t = OpenTarget.resolve(name, home: fm.homeDirectoryForCurrentUser.path, isFolder: isFolder,
                                      list: { (try? fm.contentsOfDirectory(atPath: $0)) ?? [] }) {
            return t
        }
        guard !name.hasPrefix("/"), !name.hasPrefix("~") else { return nil }
        return ApplicationNames.running(name, in: NSWorkspace.shared.runningApplications) {
            ApplicationNames.installed(name)
        }
    }

    /// Opens the app (NSWorkspace) or the folder (in Finder). `activate`:
    /// bring it forward (drive); background opens without taking focus.
    /// Returns an error string or nil. Replaceable in tests.
    public var performOpen: (OpenTarget, Bool) -> String? = { target, activate in
        let ws = NSWorkspace.shared
        let cfg = NSWorkspace.OpenConfiguration()
        cfg.activates = activate
        let done = DispatchSemaphore(value: 0)
        var failed = false
        switch target {
        case .link(let url, let browser):
            if let browser {
                ws.open([url], withApplicationAt: browser, configuration: cfg) { _, e in
                    failed = e != nil
                    done.signal()
                }
            } else {
                ws.open(url, configuration: cfg) { _, e in
                    failed = e != nil
                    done.signal()
                }
            }
        case .app(let path):
            ws.openApplication(at: URL(fileURLWithPath: path), configuration: cfg) { _, e in
                failed = e != nil
                done.signal()
            }
        case .folder(let path):
            // Finder, never the folder's default handler: a folder only ever shows in Finder.
            guard let finder = ws.urlForApplication(withBundleIdentifier: "com.apple.finder") else { return "open_failed" }
            ws.open([URL(fileURLWithPath: path, isDirectory: true)], withApplicationAt: finder, configuration: cfg) { _, e in
                failed = e != nil
                done.signal()
            }
        }
        if done.wait(timeout: .now() + 5) == .timedOut { return "open_timeout" }
        return failed ? "open_failed" : nil
    }

    /// Set by the session. Missing capture identity must never select a default browser.
    public var targetBrowser: () -> URL? = { nil }
    /// Only an active task can remember its last successful app open.
    /// Direct commands with no task leave the default browser alone.
    struct TaskOpens {
        var lastApp: URL?
    }
    var taskOpens: TaskOpens?

    /// Whether this app can open the web link (a browser). Compared by bundle
    /// id: Safari's real path is in a cryptex, not the /Applications path.
    var isBrowser: (URL, URL) -> Bool = { app, url in
        guard let id = Bundle(url: app)?.bundleIdentifier?.lowercased() else { return false }
        return NSWorkspace.shared.urlsForApplications(toOpen: url)
            .contains { Bundle(url: $0)?.bundleIdentifier?.lowercased() == id }
    }
    public var defaultHandler: (URL) -> URL? = { NSWorkspace.shared.urlForApplication(toOpen: $0) }

    /// With a target app, `open` may only bring that app forward.
    func isTargetApp(_ path: String) -> Bool {
        guard let t = targetApp?.lowercased() else { return true }
        let url = URL(fileURLWithPath: path).standardizedFileURL
        if let running = Apps.find(t)?.bundleURL?.standardizedFileURL, running == url { return true }
        if url.deletingPathExtension().lastPathComponent.lowercased() == t { return true }
        return Bundle(url: url)?.bundleIdentifier?.lowercased() == t
    }

    /// `open "name"`: no input events. Background opens without bringing
    /// anything forward; drive brings it forward. A session with a target app
    /// opens only that app. Drive reports only the opened app's display name
    /// for verification.
    func open(_ name: String, bindLive: Bool = false) -> ExecOutcome {
        func fail(_ why: String) -> ExecOutcome { ExecOutcome(ok: false, error: why, via: "none") }
        let target: OpenTarget
        do {
            if let url = try OpenTarget.linkURL(name) {
                var browser: URL?
                if targetApp != nil {
                    guard url.scheme?.lowercased() != "mailto", let app = targetBrowser() else {
                        return fail("off_target_app")
                    }
                    browser = app
                } else if let scheme = url.scheme?.lowercased(), scheme == "http" || scheme == "https",
                          let opened = taskOpens?.lastApp, isBrowser(opened, url) {
                    // "open Safari, then the page": the page belongs in the
                    // browser this task just opened. Without one it goes to
                    // the default browser, even when another browser is in front.
                    browser = opened
                }
                target = .link(url: url, browser: browser)
            } else {
                guard let resolved = resolveOpen(name) else { return fail("open_not_found") }
                target = resolved
            }
        } catch let error as OpenTarget.LinkError {
            return fail(error.rawValue)
        } catch {
            return fail("open_invalid_url")
        }
        let kind: String
        switch target {
        case .link(let url, _):
            kind = url.scheme?.lowercased() == "mailto" ? "draft" : "url"
        case .app(let path):
            kind = "app"
            if !isTargetApp(path) { return fail("off_target_app") }
        case .folder:
            kind = "folder"
            if targetApp != nil { return fail("off_target_app") }
        }
        if let veto = activePreDispatchCheck?() { return fail(veto) }
        let t = clock.now()
        if let err = performOpen(target, mode == .drive) { return fail(err) }
        switch target {
        case .app(let path): taskOpens?.lastApp = URL(fileURLWithPath: path)
        case .folder: taskOpens?.lastApp = nil
        case .link: break
        }
        // Background opens without bringing the app forward, so nothing says
        // where the next keys go: a `press cmd+l` straight after `open
        // "Safari"` came back as no_target_app, or went to the app used before.
        // The app just opened is now the one that receives pointless commands
        // (keys, typing) until a click names another.
        if mode == .background, held.isEmpty {
            launchingPath = nil
            switch target {
            case .app(let path):
                // NSWorkspace's list of running apps catches up on the main
                // run loop, after the launch completes: an app that was not
                // running can be missing from it here. Keys then went to the
                // app in front ("open calculator and add 2 and 2" typed into
                // Finder, public benchmark). Its keys wait for it instead.
                let running = runningPID(path)
                if bindLive, targetApp == nil {
                    let instance = running.flatMap(processIdentity)
                    stateLock.withLock { openedLive = (path, instance) }
                }
                if let pid = running {
                    lastPID = pid
                } else {
                    lastPID = nil
                    launchingPath = path
                }
            case .link(let url, let browser):
                // A following key must not go to the app used before the link.
                lastPID = (browser ?? defaultHandler(url)).flatMap { runningPID($0.path) }
            case .folder: break
            }
        }
        var observed = ["open": kind]
        if mode == .drive, case .app(let path) = target {
            if bindLive { observed["opened_bundle"] = Bundle(path: path)?.bundleIdentifier }
            if let pid = runningPID(path), let app = NSRunningApplication(processIdentifier: pid), app.bundleURL?.path == path {
                observed["opened_app"] = app.localizedName
            }
        }
        return ExecOutcome(ok: true, via: "workspace", postedAt: t, observed: observed)
    }

    // MARK: - copy X Y W H

    /// Largest picture accepted for the clipboard (a full 1280 px frame as PNG is well under this).
    public static let maxClipboardPNG = 12 * 1024 * 1024

    /// Puts PNG data on the general pasteboard. Replaceable in tests.
    public var writeClipboard: (Data) -> Bool = { png in
        guard NSImage(data: png) != nil else { return false }
        let pb = NSPasteboard.general
        pb.clearContents()
        return pb.setData(png, forType: .png)
    }

    /// `copy X Y W H`: the picture the brain sent with the command goes to the
    /// clipboard. No input events.
    public func copyPicture(_ png: Data?) -> ExecOutcome {
        func fail(_ why: String) -> ExecOutcome { ExecOutcome(ok: false, error: why, via: "none") }
        guard let png, !png.isEmpty, png.count <= Self.maxClipboardPNG,
              png.starts(with: [0x89, 0x50, 0x4E, 0x47]) else { return fail("bad_command: copy came without a picture") }
        let t = clock.now()
        guard writeClipboard(png) else { return fail("copy_failed") }
        return ExecOutcome(ok: true, via: "clipboard", postedAt: t, observed: ["copied": "picture"])
    }

    /// The running process for an app bundle path. Replaceable in tests.
    public var runningPID: (String) -> pid_t? = { path in
        let url = URL(fileURLWithPath: path).standardizedFileURL
        return NSWorkspace.shared.runningApplications.first { $0.bundleURL?.standardizedFileURL == url }?.processIdentifier
    }

    var processIdentity: (pid_t) -> ProcessIdentity? = ProcessIdentity.of
    private var openedLive: (path: String, instance: ProcessIdentity?)?

    private func matchesLiveOpen(_ pid: pid_t, commandID: String?) -> Bool {
        guard commandID != nil, let opened = stateLock.withLock({ openedLive }) else { return true }
        guard runningPID(opened.path) == pid, let current = processIdentity(pid) else { return false }
        // A cold launch may first appear on the command following open.
        return stateLock.withLock {
            guard openedLive?.path == opened.path else { return false }
            if openedLive?.instance == nil { openedLive?.instance = current }
            return openedLive?.instance == current
        }
    }

    /// The app a Background `open` launched that was not in the running list
    /// yet (bundle path); nil once found, or after a click names another app.
    private var _launchingPath: String?
    public var launchingPath: String? {
        get { stateLock.withLock { _launchingPath } }
        set { stateLock.withLock { _launchingPath = newValue } }
    }
    /// How long a key line waits for that app to appear. Replaceable in tests.
    public var launchWait: TimeInterval = 2.0

    /// `runningPID(path)`, asked again every 50 ms for up to `launchWait`.
    func waitRunning(_ path: String) -> pid_t? {
        let deadline = Date().addingTimeInterval(launchWait)
        while true {
            if cancelled { return nil }
            if let pid = runningPID(path) { return pid }
            if Date() >= deadline { return nil }
            waitCancelable(ms: 50)
        }
    }

    // MARK: element commands (press #N, type #N "...", focus #N)

    /// Act on an element of an `ax.elements` table. Refuses an element that
    /// is not in the target app (`off_target_element`) and one whose role,
    /// name, frame or dialog changed since the table was sent (`stale_target`).
    /// Dry-run only re-reads it. Otherwise the AX action comes first; when the
    /// element has none, the command falls back to a click or typed keys at
    /// the element (the same path, and checks, as pixel commands).
    /// `axOnly` (the brain's fast safety path): never fall back to a click or
    /// typed keys at the element's centre when AX focus or press fails;
    /// refuse with `ax_focus_failed` instead, so the brain checks the line
    /// the normal way before it is sent again.
    public func executeElement(_ cmd: Command, node: AXNode, expected: ElementSnapshot, mapping: Mapping?,
                               axOnly: Bool = false, visibleOnly: Bool = false, isCurrent: @escaping () -> Bool = { true }) -> ExecOutcome {
        cancelled = false
        let outerCheck = activePreDispatchCheck
        activePreDispatchCheck = { isCurrent() ? outerCheck?() : "stale_target" }
        defer { activePreDispatchCheck = outerCheck }
        _ = takeFileRowSelection()
        injected.begin()
        defer { injected.end() }
        let selection: SelectedAll? = stateLock.withLock {
            defer { _selectedAll = nil }
            return _selectedAll
        }
        func fail(_ why: String, _ detail: String? = nil) -> ExecOutcome {
            ExecOutcome(ok: false, error: why, via: "none", observed: detail.map { ["detail": $0] } ?? [:])
        }
        let pid: pid_t
        if visibleOnly {
            guard axOnly, held.isEmpty, selection == nil, isCurrent(), !node.isSecure else { return fail("stale_target") }
            if let name = targetApp {
                guard let match = Apps.find(name) else { return fail("no_target_app") }
                pid = match.processIdentifier
            } else {
                guard let front = Apps.frontmost else { return fail("stale_target") }
                pid = front.processIdentifier
            }
        } else {
            guard let name = targetApp, let match = Apps.find(name) else { return fail("no_target_app") }
            pid = match.processIdentifier
        }
        guard expected.pid == pid, node.pid == pid else { return fail("off_target_element") }
        if pid == ownPID, !cmd.isShow { return refuseOwnInput([]) }
        if expected.rowID != nil || expected.dialog != nil {
            guard isCurrent(), !cancelled, !node.isSecure else { return fail("stale_target") }
        }
        // A button can keep its name and position while the question changes.
        // Read just the listed dialog, then refresh the control itself.
        var dialogMatches = true
        if let text = expected.dialog, expected.rowID == nil {
            dialogMatches = ElementContext.currentDialogText(from: node.parent) { isCurrent() && !cancelled && $0.pid == pid } == text
        }
        let now = ElementReader.snapshot(node)
        if let why = ElementCheck.changed(expected, now) { return fail("stale_target", why) }
        guard let now else { return fail("stale_target", "element gone") }
        guard isCurrent(), !cancelled else { return fail("stale_target") }
        if !cmd.isShow {
            if case .focusElement = cmd {} else if !now.enabled { return fail("element_disabled") }
            if !held.isEmpty && lastPID != pid {
                releaseAll()
                return fail("target_changed")
            }
        }
        guard dialogMatches else { return fail("stale_target", "dialog changed") }
        // A list can reuse a control in another row. Parent reads can take
        // time, so keep the original control and Stop checks on both sides.
        if let id = expected.rowID {
            let context = ElementContext.currentContext(from: node.parent, readDialog: expected.dialog != nil,
                                                        rowIdentifier: { $0.identifier }) {
                isCurrent() && !cancelled && $0.pid == pid
            }
            guard isCurrent(), !cancelled else { return fail("stale_target") }
            guard context.rowID == id else { return fail("stale_target", "row changed") }
            guard context.dialog == expected.dialog else { return fail("stale_target", "dialog changed") }
            guard ElementReader.snapshot(node) == now, isCurrent(), !cancelled else { return fail("stale_target") }
        }
        if visibleOnly {
            guard VisibleControls.visible(node, expected), isCurrent(), !cancelled else { return fail("stale_target") }
        }
        let center = now.center.map { CGPoint(x: $0.x, y: $0.y) }
        if cmd.isShow {
            // Re-read and checked like any element line; then only shown.
            var out = ExecOutcome(ok: true, via: "overlay", postedAt: clock.now(), observed: node.summary, cursor: center)
            if now.frame.count == 4 { out.area = CGRect(x: now.frame[0], y: now.frame[1], width: now.frame[2], height: now.frame[3]) }
            return out
        }
        lastPID = pid
        let app = AXNode.application(pid: pid)
        let t = clock.now()

        func focus() -> Bool {
            isCurrent() && !cancelled && node.set(kAXFocusedAttribute, kCFBooleanTrue)
        }
        // The pixel path at the element's centre, for elements without the AX action.
        func atCenter(_ c: Command) -> ExecOutcome {
            guard isCurrent(), !cancelled else { return fail("stale_target") }
            if axOnly { return Self.axFocusFailed }
            guard let p = center, let m = mapping, let shot = m.toShot(Double(p.x), Double(p.y)) else {
                return fail("no_frame_mapping")
            }
            switch c {
            case .click: return execute(.click(x: shot.x, y: shot.y, button: .left, count: 1), mapping: m)
            default: return execute(c, mapping: m)
            }
        }

        switch cmd {
        case .pressElement:
            if mode == .background || (mode == .drive && restrictClicksToTarget && linkedDisplay == nil),
               preferAX, held.isEmpty, node.isText, let center,
               let capture = boundTarget(), capture.pid == pid,
               let hit = Self.fileRowHit(pid: pid, point: center, expected: node) {
                if axOnly { return Self.axFocusFailed }
                return selectFileRow(hit, at: center, target: capture, planned: [])
            }
            if node.isText {
                if focus() { return ExecOutcome(ok: true, via: "ax-focus", postedAt: t, observed: node.summary, cursor: center) }
            } else if node.actions.contains(kAXPressAction) {
                guard isCurrent(), !cancelled else { return fail("stale_target") }
                guard node.perform(kAXPressAction) else {
                    return ExecOutcome(ok: false, error: "press_unverified", via: "ax-press", postedAt: t, cursor: center)
                }
                return ExecOutcome(ok: true, via: "ax-press", postedAt: t, observed: node.summary, cursor: center)
            }
            return atCenter(.click(x: 0, y: 0, button: .left, count: 1))
        case .focusElement:
            if focus() { return ExecOutcome(ok: true, via: "ax-focus", postedAt: t, observed: node.summary, cursor: center) }
            return atCenter(.click(x: 0, y: 0, button: .left, count: 1))
        case .typeElement(_, let text):
            if let selection {
                var out = replaceSelection(selection, text: text, pid: pid, requested: node, planned: [])
                if out.ok { out.cursor = center }
                return out
            }
            var out = typeIntoElement(text, pid: pid, mapping: mapping, focus: focus, axOnly: axOnly,
                                      axInsert: { self.axType(text, app: app, planned: [], expected: node) },
                                      clickCenter: { atCenter(.click(x: 0, y: 0, button: .left, count: 1)) })
            if out.ok { out.cursor = center }
            return out
        default:
            return fail("bad_command: not an element command")
        }
    }

    /// `type #N`: focus the field (or click it), insert the text through AX,
    /// else fall back to key events. In drive mode key events go to the
    /// system, that is to the frontmost app, and AX focus does not bring the
    /// target forward, so the fallback runs only while the target is
    /// frontmost: if it is not, the element's centre is clicked (the pixel
    /// path, with its window checks) and the target must then be frontmost,
    /// otherwise nothing is typed (`off_target_element`). Background mode
    /// posts keys to the target's pid, so it needs no such check.
    /// `axOnly`: no click at the centre; a field that refuses AX focus, or a
    /// drive-mode target that is not frontmost, refuses with `ax_focus_failed`.
    static let axFocusFailed = ExecOutcome(ok: false, error: "ax_focus_failed", via: "none",
                                           observed: ["detail": "the field refused AX focus; nothing was clicked or typed"])

    func typeIntoElement(_ text: String, pid: pid_t, mapping: Mapping?, focus: () -> Bool, axOnly: Bool = false,
                         axInsert: () -> ExecOutcome?, clickCenter: () -> ExecOutcome) -> ExecOutcome {
        func refusal() -> ExecOutcome? {
            if let veto = activePreDispatchCheck?() { return ExecOutcome(ok: false, error: veto, via: "none") }
            return cancelled ? ExecOutcome(ok: false, error: "stale_target", via: "none") : nil
        }
        if let refused = refusal() { return refused }
        var clicked = false
        if !focus() {
            if let refused = refusal() { return refused }
            if axOnly { return Self.axFocusFailed }
            let c = clickCenter()
            guard c.ok else { return c }
            clicked = true
        }
        if let refused = refusal() { return refused }
        if let out = axInsert() { return out }
        if mode == .drive && frontmostPID() != pid {
            if !clicked {
                if let refused = refusal() { return refused }
                if axOnly { return Self.axFocusFailed }
                let c = clickCenter()
                guard c.ok else { return c }
            }
            guard waitFrontmost(pid) else {
                return ExecOutcome(ok: false, error: "off_target_element", via: "none",
                                   observed: ["detail": "target app is not frontmost; keys would reach another app"])
            }
        }
        if let refused = refusal() { return refused }
        let prevPreferAX = preferAX
        preferAX = false
        defer { preferAX = prevPreferAX }
        return execute(.type(text: text), mapping: mapping)  // keys to the focused field
    }

    func waitFrontmost(_ pid: pid_t) -> Bool {
        let deadline = Date().addingTimeInterval(frontmostWait)
        while true {
            if cancelled { return false }
            if frontmostPID() == pid { return true }
            if !(Date() < deadline) { return false }  // `<` only: see #1167
            usleep(20_000)
        }
    }

    // MARK: - Stop

    /// Snapshot of held OS inputs cleared atomically in memory so a `CGEventTap`
    /// callback can drain held state synchronously without blocking on `CGEventPost`.
    public struct ReleasePlan: Sendable {
        public let names: [String]
        let events: [OSEvent]
        let keysPID: pid_t?
        let bgPID: pid_t?
    }

    public func takeHeldForRelease() -> ReleasePlan {
        stateLock.withLock {
            _selectedAll = nil
            clickedField = nil
            fileRowSelection = nil
            openedLive = nil
            let names = _held.names
            guard !names.isEmpty else {
                return ReleasePlan(names: [], events: [], keysPID: nil, bgPID: nil)
            }
            // Esc twice, a takeover, a closed connection or a crash: the button
            // goes back to where it went down before it is let go.
            let evs = EventPlanner.releaseAll(&_held, at: _pressedAt.map { (x: Double($0.x), y: Double($0.y)) })
            _pressedAt = nil
            return ReleasePlan(names: names, events: evs, keysPID: _keyPID, bgPID: _lastPID)
        }
    }

    public func postRelease(_ plan: ReleasePlan) {
        guard !plan.names.isEmpty else { return }
        postLock.withLock {
            switch mode {
            case .drive:
                // Private Drive posted keys to the shared app: release them there.
                let keys: PostTarget = plan.keysPID.map { .process($0) } ?? .system
                for e in plan.events { try? poster.post(e, to: Self.isKey(e) ? keys : .system) }
            case .background:
                if let pid = plan.bgPID { for e in plan.events { try? poster.post(e, to: .process(pid)) } }
            }
        }
    }

    /// Release every held key and button. Returns the names released
    /// (for `computer.input.nack.released`). Thread-safe: serialized against
    /// `postAll` via `postLock` so after `cancel()` no late `keyDown`/`mouseDown`
    /// can be posted after release completes.
    @discardableResult
    public func releaseAll() -> [String] {
        postLock.withLock {
            let plan = takeHeldForRelease()
            guard !plan.names.isEmpty else { return [] }
            switch mode {
            case .drive:
                let keys: PostTarget = plan.keysPID.map { .process($0) } ?? .system
                for e in plan.events { try? poster.post(e, to: Self.isKey(e) ? keys : .system) }
            case .background:
                if let pid = plan.bgPID { for e in plan.events { try? poster.post(e, to: .process(pid)) } }
            }
            return plan.names
        }
    }
}
