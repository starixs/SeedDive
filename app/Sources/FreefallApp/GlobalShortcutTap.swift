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

    /// Synchronously notifies Drive-mode session while Left Shift is lazily held
    /// so queued clicks wait until the chord finishes or flushes.
    var onLazyModifierStateChanged: ((Bool) -> Void)?
    /// Synchronously notifies Drive-mode session when a swallowed chord's Left
    /// Shift key-up is also swallowed so `pump()` resumes immediately.
    var onSwallowedModifierRelease: (() -> Void)?

    private var bindings: [Binding] = []
    private var swallowedKeyCodes: Set<UInt16> = []
    private var deferredLeftShiftDown: CGEvent?
    private var hasDeferredLeftShift = false
    private var swallowedChordDuringDeferredShift = false
    private var tap: CFMachPort?
    private var source: CFRunLoopSource?

    var isActive: Bool { tap != nil }
    var isEnabled: Bool { tap.map { CGEvent.tapIsEnabled(tap: $0) } ?? false }
    var hasBindings: Bool { !bindings.isEmpty }

    private var hasLeftShiftOnlyBinding: Bool {
        bindings.contains { $0.shortcut.modifiers == [.leftShift] }
    }

    private func clearDeferredLeftShiftState() {
        let wasDeferred = hasDeferredLeftShift
        hasDeferredLeftShift = false
        swallowedChordDuringDeferredShift = false
        if wasDeferred {
            onLazyModifierStateChanged?(false)
        }
    }

    private func resetDeferredLeftShift() {
        deferredLeftShiftDown = nil
        clearDeferredLeftShiftState()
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
        guard userData != StarDive.eventTag else { return .passThrough }
        if Self.isSuspendedForRecording {
            if hasDeferredLeftShift {
                let wasChord = swallowedChordDuringDeferredShift
                clearDeferredLeftShiftState()
                if !wasChord {
                    switch kind {
                    case .keyDown(_, let rawFlags, _), .flagsChanged(_, let rawFlags), .flushModifier(let rawFlags):
                        if Self.isLeftShiftBitSet(rawFlags) {
                            return .flushDeferredThenPassThrough
                        }
                    case .keyUp:
                        break
                    }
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
                    swallowedChordDuringDeferredShift = false
                    onLazyModifierStateChanged?(true)
                    return .swallow
                }
                return .passThrough
            }

            if isPureLeftShiftDown && keyCode == Self.leftShiftKeyCode {
                // Duplicate/coalesced Left Shift down while already deferred.
                return .swallow
            }

            let leftShiftReleased = !leftShiftBit || (sig & CGEventFlags.maskShift.rawValue) == 0
            let wasChord = swallowedChordDuringDeferredShift
            clearDeferredLeftShiftState()
            if leftShiftReleased {
                if wasChord {
                    onSwallowedModifierRelease?()
                    return (sig == 0 && !rightShiftBit) ? .swallow : .passThrough
                }
                // Solo Left Shift tap: replay Shift down immediately before Shift up
                // so the user's Chinese/English IME switch keeps working normally.
                return .flushDeferredThenPassThrough
            }
            // Another modifier was added while Left Shift is still held (e.g. Shift+Cmd):
            // replay Left Shift down before forwarding the combined modifier change.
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
                return Self.isLeftShiftBitSet(rawFlags) ? .flushDeferredThenPassThrough : .passThrough
            }
            return .passThrough

        case .keyUp(let keyCode):
            // Never flush deferred Left Shift on an unrelated rollover keyUp.
            return swallowedKeyCodes.remove(keyCode) != nil ? .swallow : .passThrough

        case .flushModifier(let rawFlags):
            if hasDeferredLeftShift {
                clearDeferredLeftShiftState()
                return Self.isLeftShiftBitSet(rawFlags) ? .flushDeferredThenPassThrough : .passThrough
            }
            return .passThrough
        }
    }

    private static func isLeftShiftBitSet(_ rawFlags: UInt64) -> Bool {
        (rawFlags & CGEventFlags.maskShift.rawValue) != 0 && (rawFlags & Shortcut.deviceLeftShiftMask) != 0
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
             .leftMouseDragged, .rightMouseDragged, .otherMouseDragged,
             .scrollWheel:
            kind = .flushModifier(rawFlags: rawFlags)
        default:
            return event
        }
        let result = processEvent(kind, userData: userData, dispatchAsync: dispatchAsync)
        switch result {
        case .swallow:
            if hasDeferredLeftShift && deferredLeftShiftDown == nil && type == .flagsChanged {
                deferredLeftShiftDown = event.copy()
            } else if !hasDeferredLeftShift {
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
            .leftMouseDragged, .rightMouseDragged, .otherMouseDragged,
            .scrollWheel,
        ]
        let mask = types.reduce(CGEventMask(0)) { $0 | (CGEventMask(1) << $1.rawValue) }
        let ref = Unmanaged.passUnretained(self).toOpaque()
        let cb: CGEventTapCallBack = { proxy, type, event, refcon in
            guard let refcon else { return Unmanaged.passUnretained(event) }
            let me = Unmanaged<GlobalShortcutTap>.fromOpaque(refcon).takeUnretainedValue()
            if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
                me.swallowedKeyCodes.removeAll()
                me.resetDeferredLeftShift()
                if let t = me.tap { CGEvent.tapEnable(tap: t, enable: true) }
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
            return false
        }
        tap = t
        source = CFMachPortCreateRunLoopSource(nil, t, 0)
        CFRunLoopAddSource(CFRunLoopGetMain(), source, .commonModes)
        CGEvent.tapEnable(tap: t, enable: true)
        return CGEvent.tapIsEnabled(tap: t)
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
