import CoreGraphics
import Foundation
import FreefallCore

/// Listen-only CGEventTap: tells the session when the user touches the mouse
/// or keyboard (stop, NACK) and when Esc is pressed twice (stop everything).
/// It never modifies or blocks events. Events StarDive posts carry
/// `StarDive.eventTag` and are ignored.
public final class UserInputTap {
    public var onDecision: ((InputArbiter.Decision, ObservedInput) -> Void)?
    /// Every Esc the user presses (not ours): stops speech and clears ink.
    public var onEscape: (() -> Void)?
    /// Whether the session is planning or running a command the user can interrupt.
    public var agentBusy: () -> Bool = { false }
    public private(set) var arbiter = InputArbiter()
    public private(set) var error: String?
    public private(set) var timeoutDisableCount = 0
    public private(set) var userInputDisableCount = 0
    public private(set) var reenableFailureCount = 0
    var logger: ClientLogStore = .shared
    let clock: SessionClock
    var tap: CFMachPort?
    var source: CFRunLoopSource?

    public init(clock: SessionClock) { self.clock = clock }

    /// Handles `.tapDisabledByTimeout` / `.tapDisabledByUserInput`, increments
    /// counters, attempts re-enable, and records a redacted diagnostic log.
    @discardableResult
    func handleTapDisabled(type: CGEventType, reenable: (() -> Bool)? = nil) -> Bool {
        let reason: String
        if type == .tapDisabledByTimeout {
            timeoutDisableCount += 1
            reason = "timeout"
        } else {
            userInputDisableCount += 1
            reason = "user_input"
        }
        let enabled: Bool
        if let reenable {
            enabled = reenable()
        } else if let t = tap {
            CGEvent.tapEnable(tap: t, enable: true)
            enabled = CGEvent.tapIsEnabled(tap: t)
        } else {
            enabled = false
        }
        if !enabled {
            reenableFailureCount += 1
        }
        logger.log(
            .input,
            level: enabled ? .warning : .error,
            "user input tap disabled reason=\(reason) reenabled=\(enabled) timeout_count=\(timeoutDisableCount) user_input_count=\(userInputDisableCount) failures=\(reenableFailureCount)"
        )
        return enabled
    }

    public static let mask: CGEventMask = {
        let types: [CGEventType] = [.keyDown, .keyUp, .flagsChanged, .leftMouseDown, .rightMouseDown, .otherMouseDown,
                                    .leftMouseUp, .mouseMoved, .leftMouseDragged, .rightMouseDragged, .scrollWheel]
        return types.reduce(CGEventMask(0)) { $0 | (CGEventMask(1) << $1.rawValue) }
    }()

    /// Reduce a CGEvent to what the arbiter needs using the unified `SessionClock`.
    /// Prefers hardware `event.timestamp` (monotonic uptime nanoseconds, same clock
    /// domain as ScreenCaptureKit `displayTime`) and falls back to `clock.now()` for
    /// synthetic events whose timestamp is zero.
    public static func observe(_ type: CGEventType, _ event: CGEvent, clock: SessionClock) -> ObservedInput? {
        let time = clock.resolveEventTime(eventTimestampNanos: event.timestamp)
        return observe(type, event, time: time)
    }

    /// Reduce a CGEvent to what the arbiter needs. Pure; tests feed synthetic events.
    public static func observe(_ type: CGEventType, _ event: CGEvent, time: Double) -> ObservedInput? {
        let kind: ObservedInput.Kind
        switch type {
        case .keyDown: kind = .keyDown
        case .keyUp: kind = .keyUp
        case .flagsChanged: kind = .flagsChanged
        case .leftMouseDown, .rightMouseDown, .otherMouseDown: kind = .mouseDown
        case .leftMouseUp, .rightMouseUp, .otherMouseUp: kind = .mouseUp
        case .mouseMoved: kind = .mouseMove
        case .leftMouseDragged, .rightMouseDragged, .otherMouseDragged: kind = .mouseDrag
        case .scrollWheel: kind = .scroll
        default: return nil
        }
        let isKey = kind == .keyDown || kind == .keyUp || kind == .flagsChanged
        let code = (kind == .keyDown || kind == .keyUp) ? UInt16(event.getIntegerValueField(.keyboardEventKeycode)) : nil
        let p = isKey ? nil : Optional(event.location)
        let flags = kind == .flagsChanged ? Optional(event.flags.rawValue & modifierMask) : nil
        let rawFlags = (kind == .keyDown || kind == .flagsChanged) ? Optional(event.flags.rawValue) : nil
        return ObservedInput(kind: kind, keyCode: code, userData: event.getIntegerValueField(.eventSourceUserData), time: time,
                             x: p.map { Double($0.x) }, y: p.map { Double($0.y) }, flags: flags, rawFlags: rawFlags)
    }

    /// The device-independent modifier bits: caps lock, shift, control,
    /// option, command and fn. Side (left/right) and coalescing bits are left
    /// out, so a remapper's virtual keyboard reporting the same modifiers
    /// counts as the same state (#371).
    public static let modifierMask: UInt64 = (CGEventFlags.maskAlphaShift.rawValue | CGEventFlags.maskShift.rawValue
        | CGEventFlags.maskControl.rawValue | CGEventFlags.maskAlternate.rawValue | CGEventFlags.maskCommand.rawValue
        | CGEventFlags.maskSecondaryFn.rawValue)

    /// How much pointer motion counts as the user taking over.
    public var tolerance: PointerTolerance = .standard {
        didSet { arbiter.apply(tolerance) }
    }

    /// Feed one event through the arbiter (also used by tests).
    @discardableResult
    public func handle(_ input: ObservedInput) -> InputArbiter.Decision {
        if input.kind == .keyDown, input.keyCode == 53, !input.isOurs { onEscape?() }
        let d = arbiter.observe(input, agentBusy: agentBusy())
        if d != .ignore { onDecision?(d, input) }
        return d
    }

    public func resetKillSwitch() { arbiter.killSwitch.reset() }

    /// Install on the main run loop. Needs Accessibility or Input Monitoring;
    /// returns false (and sets `error`) when the system refuses.
    @discardableResult
    public func start() -> Bool {
        // Prevent Mach port / run-loop source leaks on repeated start() calls.
        stop()
        error = nil
        let ref = Unmanaged.passUnretained(self).toOpaque()
        let cb: CGEventTapCallBack = { _, type, event, refcon in
            guard let refcon else { return Unmanaged.passUnretained(event) }
            let me = Unmanaged<UserInputTap>.fromOpaque(refcon).takeUnretainedValue()
            if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
                me.handleTapDisabled(type: type)
            } else if let o = UserInputTap.observe(type, event, clock: me.clock) {
                me.handle(o)
            }
            return Unmanaged.passUnretained(event)
        }
        guard let t = CGEvent.tapCreate(tap: .cgSessionEventTap, place: .headInsertEventTap, options: .listenOnly,
                                        eventsOfInterest: Self.mask, callback: cb, userInfo: ref)
        else {
            error = "cannot create the input tap (grant Accessibility or Input Monitoring)"
            logger.log(.input, level: .error, "user input tap create failed")
            return false
        }
        tap = t
        source = CFMachPortCreateRunLoopSource(nil, t, 0)
        CFRunLoopAddSource(CFRunLoopGetMain(), source, .commonModes)
        CGEvent.tapEnable(tap: t, enable: true)
        guard CGEvent.tapIsEnabled(tap: t) else {
            error = "input tap created but could not be enabled"
            logger.log(.input, level: .error, "user input tap failed to enable after creation")
            stop()
            return false
        }
        return true
    }

    public func stop() {
        if let t = tap {
            CGEvent.tapEnable(tap: t, enable: false)
            CFMachPortInvalidate(t)
        }
        if let s = source { CFRunLoopRemoveSource(CFRunLoopGetMain(), s, .commonModes) }
        tap = nil
        source = nil
    }

    deinit {
        stop()
    }
}
