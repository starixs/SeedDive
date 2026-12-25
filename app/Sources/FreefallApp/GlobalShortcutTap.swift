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

    enum Action: Equatable { case passThrough, swallow }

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

    private var bindings: [Binding] = []
    private var swallowedKeyCodes: Set<UInt16> = []
    private var tap: CFMachPort?
    private var source: CFRunLoopSource?

    var isActive: Bool { tap != nil }
    var isEnabled: Bool { tap.map { CGEvent.tapIsEnabled(tap: $0) } ?? false }
    var hasBindings: Bool { !bindings.isEmpty }

    func setBindings(_ next: [Binding]) {
        bindings = next
        swallowedKeyCodes.removeAll()
    }

    /// Pure event decision & dispatch helper so tests can verify swallowing,
    /// Right Shift passthrough, autorepeat deduplication and recording suspension.
    @discardableResult
    func handleEvent(
        isKeyDown: Bool,
        keyCode: UInt16,
        rawFlags: UInt64,
        userData: Int64,
        isAutorepeat: Bool,
        dispatchAsync: Bool = false
    ) -> Action {
        guard !Self.isSuspendedForRecording else { return .passThrough }
        guard userData != StarDive.eventTag else { return .passThrough }
        if !isKeyDown {
            return swallowedKeyCodes.remove(keyCode) != nil ? .swallow : .passThrough
        }
        guard let matched = bindings.first(where: { $0.shortcut.matchesEventTap(keyCode: keyCode, rawFlags: rawFlags) }) else {
            // Clear any stale keyCode whose matching keyUp was lost (e.g. Secure Input).
            swallowedKeyCodes.remove(keyCode)
            return .passThrough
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

    /// Install on the main run loop. Needs Accessibility permission; returns
    /// false when the system refuses (the caller retries when permission arrives).
    @discardableResult
    func start() -> Bool {
        if let t = tap {
            CGEvent.tapEnable(tap: t, enable: true)
            if CGEvent.tapIsEnabled(tap: t) { return true }
            stop()
        }
        let mask = (CGEventMask(1) << CGEventType.keyDown.rawValue) | (CGEventMask(1) << CGEventType.keyUp.rawValue)
        let ref = Unmanaged.passUnretained(self).toOpaque()
        let cb: CGEventTapCallBack = { _, type, event, refcon in
            guard let refcon else { return Unmanaged.passUnretained(event) }
            let me = Unmanaged<GlobalShortcutTap>.fromOpaque(refcon).takeUnretainedValue()
            if type == .tapDisabledByTimeout || type == .tapDisabledByUserInput {
                me.swallowedKeyCodes.removeAll()
                if let t = me.tap { CGEvent.tapEnable(tap: t, enable: true) }
                return Unmanaged.passUnretained(event)
            }
            guard type == .keyDown || type == .keyUp else {
                return Unmanaged.passUnretained(event)
            }
            let code = UInt16(event.getIntegerValueField(.keyboardEventKeycode))
            let rawFlags = event.flags.rawValue
            let userData = event.getIntegerValueField(.eventSourceUserData)
            let isRepeat = event.getIntegerValueField(.keyboardEventAutorepeat) != 0
            let result = me.handleEvent(
                isKeyDown: type == .keyDown,
                keyCode: code,
                rawFlags: rawFlags,
                userData: userData,
                isAutorepeat: isRepeat,
                dispatchAsync: true
            )
            return result == .swallow ? nil : Unmanaged.passUnretained(event)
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
