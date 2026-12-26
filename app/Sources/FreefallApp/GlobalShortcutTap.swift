import CoreGraphics
import Foundation
import FreefallCore
import os

/// Active CGEventTap (`.headInsertEventTap`, `.defaultTap`) that intercepts
/// device-side global shortcuts (such as Left Shift + Z / Left Shift + X) while
/// StarDive is open, swallowing matched keystrokes before other apps see them
/// while letting Right Shift typing and StarDive's own synthesized events pass
/// through untouched.
final class GlobalShortcutTap {
    struct Binding {
        let shortcut: Shortcut
        /// Runs synchronously inside the tap callback before swallowing the event
        /// (must be pure-memory/non-blocking, e.g. noting Drive-mode exemption).
        let preAction: (() -> Void)?
        let action: () -> Void

        init(shortcut: Shortcut, preAction: (() -> Void)? = nil, action: @escaping () -> Void) {
            self.shortcut = shortcut
            self.preAction = preAction
            self.action = action
        }
    }

    enum Action: Equatable { case passThrough, swallow, flushDeferredThenPassThrough }

    enum TapEventKind: Equatable {
        case keyDown(keyCode: UInt16, rawFlags: UInt64, isAutorepeat: Bool)
        case keyUp(keyCode: UInt16)
        case flagsChanged(keyCode: UInt16, rawFlags: UInt64)
        case flushModifier(rawFlags: UInt64)
    }

    static let leftShiftKeyCode: UInt16 = 56
    private static let nxSysDefinedRawValue: UInt32 = 14

    private static let recordingTokens = OSAllocatedUnfairLock(initialState: Set<UUID>())

    /// Begin suspending shortcut interception while a `ShortcutRecorder` captures
    /// keys. Returns a unique token so multiple recorders never clobber each other.
    @discardableResult
    static func beginRecordingSuspension() -> UUID {
        let token = UUID()
        recordingTokens.withLock { _ = $0.insert(token) }
        return token
    }

    static func endRecordingSuspension(_ token: UUID) {
        recordingTokens.withLock { _ = $0.remove(token) }
    }

    static var isSuspendedForRecording: Bool {
        recordingTokens.withLock { !$0.isEmpty }
    }

    /// Monotonic clock for bounding solo Left Shift tap replay duration so
    /// wall-clock-timed IMEs do not toggle after a long (> 0.6s) hold.
    var now: () -> TimeInterval = { ProcessInfo.processInfo.systemUptime }
    var soloShiftMaxDuration: TimeInterval = 0.6

    /// Synchronously notifies Drive-mode session when Left Shift enters lazy
    /// deferral so `muteModifierGrace` arms even if `GlobalShortcutTap` sits
    /// ahead of `UserInputTap`.
    var onLazyModifierDown: (() -> Void)?
    /// Synchronously notifies Drive-mode session when a swallowed chord's Left
    /// Shift key-up is also swallowed (or when the tap resets/stops) so `pump()`
    /// resumes immediately without waiting for the 0.8s safety cap.
    var onSwallowedModifierRelease: (() -> Void)?

    private struct DisableStats {
        var timeoutCount = 0
        var userInputCount = 0
        var reenableFailureCount = 0
    }

    private let disableStats = OSAllocatedUnfairLock(initialState: DisableStats())
    var timeoutDisableCount: Int { disableStats.withLock { $0.timeoutCount } }
    var userInputDisableCount: Int { disableStats.withLock { $0.userInputCount } }
    var reenableFailureCount: Int { disableStats.withLock { $0.reenableFailureCount } }
    var logger: ClientLogStore = .shared

    private var bindings: [Binding] = []
    private var swallowedKeyCodes: Set<UInt16> = []
    private var deferredLeftShiftDown: CGEvent?
    private var hasDeferredLeftShift = false
    private var deferredLeftShiftAt: TimeInterval = 0
    private var swallowedChordDuringDeferredShift = false
    private var shouldRefreshDeferredCopy = false
    private var tap: CFMachPort?
    private var source: CFRunLoopSource?

    var isActive: Bool { tap != nil }
    var isEnabled: Bool { tap.map { CGEvent.tapIsEnabled(tap: $0) } ?? false }
    var hasBindings: Bool { !bindings.isEmpty }

    private var hasLeftShiftOnlyBinding: Bool {
        bindings.contains { $0.shortcut.modifiers == [.leftShift] }
    }

    private func clearDeferredLeftShiftState() {
        hasDeferredLeftShift = false
        deferredLeftShiftAt = 0
        swallowedChordDuringDeferredShift = false
        shouldRefreshDeferredCopy = false
    }

    private func resetDeferredLeftShift(notifyRelease: Bool = true) {
        let wasDeferred = hasDeferredLeftShift
        deferredLeftShiftDown = nil
        clearDeferredLeftShiftState()
        if notifyRelease && wasDeferred {
            onSwallowedModifierRelease?()
        }
    }

    func setBindings(_ next: [Binding]) {
        bindings = next
        swallowedKeyCodes.removeAll()
        resetDeferredLeftShift()
    }

    /// Pure event decision & dispatch helper for keyDown/keyUp tests.
    @discardableResult
    func handleEvent(
        isKeyDown: Bool,
        keyCode: UInt16,
        rawFlags: UInt64,
        userData: Int64,
        isAutorepeat: Bool,
        dispatchAsync: Bool = false
    ) -> Action {
        let kind: TapEventKind = isKeyDown
            ? .keyDown(keyCode: keyCode, rawFlags: rawFlags, isAutorepeat: isAutorepeat)
            : .keyUp(keyCode: keyCode)
        return processEvent(kind, userData: userData, dispatchAsync: dispatchAsync)
    }

    /// Pure event state machine covering lazy Left Shift deferral (so swallowing
    /// Left Shift + Z / X never exposes a bare Shift down/up pair to macOS Chinese
    /// IMEs, while solo Left Shift taps, uppercase typing, and Shift+Click/Scroll
    /// continue to work natively).
    @discardableResult
    func processEvent(
        _ kind: TapEventKind,
        userData: Int64,
        dispatchAsync: Bool = false
    ) -> Action {
        shouldRefreshDeferredCopy = false
        guard userData != StarDive.eventTag else { return .passThrough }
        if Self.isSuspendedForRecording {
            if hasDeferredLeftShift {
                let wasChord = swallowedChordDuringDeferredShift
                switch kind {
                case .keyUp(let keyCode):
                    // Keep deferred Left Shift intact across unrelated rollover keyUp.
                    return swallowedKeyCodes.remove(keyCode) != nil ? .swallow : .passThrough
                case .flagsChanged(let keyCode, let rawFlags):
                    clearDeferredLeftShiftState()
                    if keyCode == Self.leftShiftKeyCode && !Self.isShiftFlagSet(rawFlags) {
                        if wasChord {
                            onSwallowedModifierRelease?()
                            return .swallow
                        }
                        return .passThrough
                    }
                    return (!wasChord && Self.isShiftFlagSet(rawFlags)) ? .flushDeferredThenPassThrough : .passThrough
                case .keyDown(_, let rawFlags, _), .flushModifier(let rawFlags):
                    clearDeferredLeftShiftState()
                    return (!wasChord && Self.isShiftFlagSet(rawFlags)) ? .flushDeferredThenPassThrough : .passThrough
                }
            }
            return .passThrough
        }

        switch kind {
        case .flagsChanged(let keyCode, let rawFlags):
            let sig = rawFlags & Shortcut.significantModifierMask
            let leftShiftBit = (rawFlags & Shortcut.deviceLeftShiftMask) != 0
            let rightShiftBit = (rawFlags & Shortcut.deviceRightShiftMask) != 0
            let isPureLeftShiftDown = (sig == CGEventFlags.maskShift.rawValue) && leftShiftBit && !rightShiftBit

            if !hasDeferredLeftShift {
                if hasLeftShiftOnlyBinding && keyCode == Self.leftShiftKeyCode && isPureLeftShiftDown {
                    hasDeferredLeftShift = true
                    deferredLeftShiftAt = now()
                    swallowedChordDuringDeferredShift = false
                    shouldRefreshDeferredCopy = true
                    onLazyModifierDown?()
                    return .swallow
                }
                return .passThrough
            }

            if isPureLeftShiftDown {
                if keyCode == 0 {
                    // Remapper (e.g. Karabiner-Elements) coalesced modifier refresh while
                    // Left Shift stays held: swallow without leaking or clearing chord state.
                    return .swallow
                }
                if keyCode == Self.leftShiftKeyCode {
                    // Physical keyboards do not autorepeat flagsChanged; a second keyCode 56
                    // Left Shift down means the previous Shift UP was lost (e.g. Secure Input).
                    // Start a fresh deferred press with a fresh timestamp and copy.
                    deferredLeftShiftAt = now()
                    swallowedChordDuringDeferredShift = false
                    shouldRefreshDeferredCopy = true
                    onLazyModifierDown?()
                    return .swallow
                }
            }

            let leftShiftReleased = !leftShiftBit || (sig & CGEventFlags.maskShift.rawValue) == 0
            let wasChord = swallowedChordDuringDeferredShift
            let heldDuration = now() - deferredLeftShiftAt
            clearDeferredLeftShiftState()
            if leftShiftReleased {
                guard keyCode == Self.leftShiftKeyCode else {
                    // Different modifier (Cmd / Right Shift / CapsLock / Fn) arrived with Left
                    // Shift already released -> prior Left Shift UP was lost to Secure Input.
                    // Discard stale deferred Shift without replaying or swallowing this key.
                    return .passThrough
                }
                if wasChord {
                    onSwallowedModifierRelease?()
                    return (sig == 0 && !rightShiftBit) ? .swallow : .passThrough
                }
                // Solo Left Shift tap: replay Shift down immediately before Shift up so
                // quick taps still toggle Chinese/English IME, while long holds (> 0.6s)
                // do not falsely trigger wall-clock-timed IMEs as a 0ms tap.
                if heldDuration <= soloShiftMaxDuration {
                    return .flushDeferredThenPassThrough
                }
                onSwallowedModifierRelease?()
                return (sig == 0 && !rightShiftBit) ? .swallow : .passThrough
            }
            // Another modifier was added while Left Shift is still held (e.g. Shift+Cmd
            // or Left Shift + Right Shift): replay Left Shift down before forwarding.
            return .flushDeferredThenPassThrough

        case .keyDown(let keyCode, let rawFlags, let isAutorepeat):
            if let matched = bindings.first(where: { $0.shortcut.matchesEventTap(keyCode: keyCode, rawFlags: rawFlags) }) {
                if hasDeferredLeftShift {
                    swallowedChordDuringDeferredShift = true
                }
                swallowedKeyCodes.insert(keyCode)
                if !isAutorepeat {
                    matched.preAction?()
                    let fn = matched.action
                    if dispatchAsync {
                        DispatchQueue.main.async { fn() }
                    } else {
                        fn()
                    }
                }
                return .swallow
            }
            // Clear any stale keyCode whose matching keyUp was lost (e.g. Secure Input).
            swallowedKeyCodes.remove(keyCode)
            if hasDeferredLeftShift {
                clearDeferredLeftShiftState()
                return Self.isShiftFlagSet(rawFlags) ? .flushDeferredThenPassThrough : .passThrough
            }
            return .passThrough

        case .keyUp(let keyCode):
            // Never flush deferred Left Shift on an unrelated rollover keyUp.
            return swallowedKeyCodes.remove(keyCode) != nil ? .swallow : .passThrough

        case .flushModifier(let rawFlags):
            if hasDeferredLeftShift {
                clearDeferredLeftShiftState()
                return Self.isShiftFlagSet(rawFlags) ? .flushDeferredThenPassThrough : .passThrough
            }
            return .passThrough
        }
    }

    private static func isShiftFlagSet(_ rawFlags: UInt64) -> Bool {
        (rawFlags & CGEventFlags.maskShift.rawValue) != 0
    }

    /// Processes a live `CGEvent`, managing the saved deferred Left Shift copy
    /// and flushing it via `postDeferred` strictly before returning the current
    /// event. Returns `nil` when the current event should be swallowed.
    func handleCGEvent(
        type: CGEventType,
        event: CGEvent,
        dispatchAsync: Bool = true,
        postDeferred: (CGEvent) -> Void
    ) -> CGEvent? {
        let rawFlags = event.flags.rawValue
        let userData = event.getIntegerValueField(.eventSourceUserData)
        let kind: TapEventKind
        switch type {
        case .keyDown:
            let code = UInt16(event.getIntegerValueField(.keyboardEventKeycode))
            let isRepeat = event.getIntegerValueField(.keyboardEventAutorepeat) != 0
            kind = .keyDown(keyCode: code, rawFlags: rawFlags, isAutorepeat: isRepeat)
        case .keyUp:
            let code = UInt16(event.getIntegerValueField(.keyboardEventKeycode))
            kind = .keyUp(keyCode: code)
        case .flagsChanged:
            let code = UInt16(event.getIntegerValueField(.keyboardEventKeycode))
            kind = .flagsChanged(keyCode: code, rawFlags: rawFlags)
        case .leftMouseDown, .rightMouseDown, .otherMouseDown,
             .leftMouseUp, .rightMouseUp, .otherMouseUp,
             .leftMouseDragged, .rightMouseDragged, .otherMouseDragged,
             .scrollWheel:
            kind = .flushModifier(rawFlags: rawFlags)
        default:
            if type.rawValue == Self.nxSysDefinedRawValue {
                kind = .flushModifier(rawFlags: rawFlags)
            } else {
                return event
            }
        }
        let result = processEvent(kind, userData: userData, dispatchAsync: dispatchAsync)
        switch result {
        case .swallow:
            if hasDeferredLeftShift {
                if (shouldRefreshDeferredCopy || deferredLeftShiftDown == nil) && type == .flagsChanged {
                    deferredLeftShiftDown = event.copy()
                }
            } else {
                deferredLeftShiftDown = nil
            }
            return nil
        case .flushDeferredThenPassThrough:
            if let saved = deferredLeftShiftDown {
                deferredLeftShiftDown = nil
                postDeferred(saved)
            }
            return event
        case .passThrough:
            if !hasDeferredLeftShift {
                deferredLeftShiftDown = nil
            }
            return event
        }
    }

    /// Records a system tap-disable event (`.tapDisabledByTimeout` or
    /// `.tapDisabledByUserInput`), clears deferred state, attempts re-enabling,
    /// and logs the outcome + cumulative counters to `logger`.
    @discardableResult
    func handleTapDisabled(type: CGEventType, reenable: () -> Bool) -> Bool {
        swallowedKeyCodes.removeAll()
        resetDeferredLeftShift()
        let reenabled = reenable()
        let reason = type == .tapDisabledByTimeout ? "timeout" : "user_input"
        let counts = disableStats.withLock { stats -> (Int, Int, Int) in
            if type == .tapDisabledByTimeout {
                stats.timeoutCount += 1
            } else {
                stats.userInputCount += 1
            }
            if !reenabled {
                stats.reenableFailureCount += 1
            }
            return (stats.timeoutCount, stats.userInputCount, stats.reenableFailureCount)
        }
        logger.log(
            .input,
            level: reenabled ? .warning : .error,
            "global_shortcut_tap disabled reason=\(reason) reenabled=\(reenabled) timeout_count=\(counts.0) user_input_count=\(counts.1) reenable_failures=\(counts.2)"
        )
        return reenabled
    }

    /// Install on the main run loop. Needs Accessibility permission; returns
    /// false when the system refuses (the caller retries when permission arrives).
    @discardableResult
    func start() -> Bool {
        if let t = tap {
            CGEvent.tapEnable(tap: t, enable: true)
            if CGEvent.tapIsEnabled(tap: t) { return true }
            stop()
        }
        let types: [CGEventType] = [
            .keyDown, .keyUp, .flagsChanged,
            .leftMouseDown, .rightMouseDown, .otherMouseDown,
            .leftMouseUp, .rightMouseUp, .otherMouseUp,
            .leftMouseDragged, .rightMouseDragged, .otherMouseDragged,
            .scrollWheel,
        ]
        var mask = types.reduce(CGEventMask(0)) { $0 | (CGEventMask(1) << $1.rawValue) }
        mask |= (CGEventMask(1) << Self.nxSysDefinedRawValue)
        let ref = Unmanaged.passUnretained(self).toOpaque()
        let cb: CGEventTapCallBack = { proxy, type, event, refcon in
            guard let refcon else { return Unmanaged.passUnretained(event) }
            let me = Unmanaged<GlobalShortcutTap>.fromOpaque(refcon).takeUnretainedValue()
            if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
                me.handleTapDisabled(type: type) {
                    guard let t = me.tap else { return false }
                    CGEvent.tapEnable(tap: t, enable: true)
                    return CGEvent.tapIsEnabled(tap: t)
                }
                return Unmanaged.passUnretained(event)
            }
            let forwarded = me.handleCGEvent(type: type, event: event, dispatchAsync: true) { saved in
                saved.tapPostEvent(proxy)
            }
            return forwarded.map { Unmanaged.passUnretained($0) }
        }
        guard let t = CGEvent.tapCreate(
            tap: .cgSessionEventTap,
            place: .headInsertEventTap,
            options: .defaultTap,
            eventsOfInterest: mask,
            callback: cb,
            userInfo: ref
        ) else {
            logger.log(.input, level: .warning, "global_shortcut_tap start failed: tapCreate returned nil")
            return false
        }
        tap = t
        source = CFMachPortCreateRunLoopSource(nil, t, 0)
        CFRunLoopAddSource(CFRunLoopGetMain(), source, .commonModes)
        CGEvent.tapEnable(tap: t, enable: true)
        let enabled = CGEvent.tapIsEnabled(tap: t)
        if !enabled {
            logger.log(.input, level: .error, "global_shortcut_tap start failed: tap not enabled")
            stop()
        }
        return enabled
    }

    func stop() {
        swallowedKeyCodes.removeAll()
        resetDeferredLeftShift()
        if let t = tap {
            CGEvent.tapEnable(tap: t, enable: false)
            CFMachPortInvalidate(t)
        }
        if let s = source {
            CFRunLoopRemoveSource(CFRunLoopGetMain(), s, .commonModes)
        }
        source = nil
        tap = nil
    }

    deinit { stop() }
}
