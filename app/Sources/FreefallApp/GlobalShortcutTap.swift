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
        let action: () -> Void
    }

    enum Action: Equatable { case passThrough, swallow }

    private static let recordingLock = OSAllocatedUnfairLock(initialState: false)
    /// True while `ShortcutRecorder` in Settings is capturing a new shortcut so
    /// the user can press Left Shift + Z / X without the tap swallowing it.
    static var suspendedForRecording: Bool {
        get { recordingLock.withLock { $0 } }
        set { recordingLock.withLock { $0 = newValue } }
    }

    private var bindings: [Binding] = []
    private var swallowedKeyCodes: Set<UInt16> = []
    private var tap: CFMachPort?
    private var source: CFRunLoopSource?

    var isActive: Bool { tap != nil }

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
        guard !Self.suspendedForRecording else { return .passThrough }
        guard userData != StarDive.eventTag else { return .passThrough }
        if !isKeyDown {
            return swallowedKeyCodes.remove(keyCode) != nil ? .swallow : .passThrough
        }
        guard let matched = bindings.first(where: { $0.shortcut.matchesEventTap(keyCode: keyCode, rawFlags: rawFlags) }) else {
            return .passThrough
        }
        swallowedKeyCodes.insert(keyCode)
        if !isAutorepeat {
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
        if tap != nil { return true }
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
        return true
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
