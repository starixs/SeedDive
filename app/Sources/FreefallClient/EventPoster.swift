import AppKit
import ApplicationServices
import CoreGraphics
import Foundation
import FreefallCore

/// Where OS events go.
public enum PostTarget: Hashable, Sendable {
    /// The HID event stream (drive mode): moves the real pointer.
    case system
    /// One process (background mode): the real pointer does not move.
    case process(pid_t)
}

public protocol EventPoster: AnyObject {
    func post(_ e: OSEvent, to target: PostTarget) throws
}

public enum PostError: Error, CustomStringConvertible, Equatable {
    case createFailed(String)
    case noPostAccess
    public var description: String {
        switch self {
        case .createFailed(let k): return "could not create \(k) event"
        case .noPostAccess: return "no permission to post events (Accessibility)"
        }
    }
}

/// Records events instead of posting them (self-test and offline tests).
public final class RecordingPoster: EventPoster {
    public private(set) var log: [(OSEvent, PostTarget)] = []
    public init() {}
    public func post(_ e: OSEvent, to target: PostTarget) throws { log.append((e, target)) }
    public func clear() { log.removeAll() }
}

/// Builds CGEvents tagged with `StarDive.eventTag` and posts them.
public final class CGEventPoster: EventPoster {
    let source: CGEventSource?
    private let stateLock = NSLock()
    /// Last position we sent to each target, used for button events without coordinates.
    var lastPoint: [PostTarget: CGPoint] = [:]

    public init() {
        source = CGEventSource(stateID: .privateState)
        source?.userData = StarDive.eventTag
        // Let our events through right after real user input.
        source?.localEventsSuppressionInterval = 0
    }

    public static var canPost: Bool { CGPreflightPostEventAccess() }
    var hasPostAccess: () -> Bool = { CGEventPoster.canPost }

    typealias Window = (id: CGWindowID, frame: CGRect)
    private var presses: [pid_t: (id: CGWindowID, number: Int)] = [:]
    private var nextNumber = 0
    private var clickWindow: (pid: pid_t, window: Window, point: CGPoint, button: MouseButton)?

    /// Visible on-screen windows belonging to `pid` in front-to-back Z-order,
    /// including floating panels, sheets, popovers, and dropdown menus up to
    /// popup-menu level, while excluding desktop layers, overlays above popups,
    /// invisible alpha-0 helpers, and degenerate bounds.
    static func matchingWindows(from info: [[String: Any]], pid: pid_t) -> [Window] {
        let maxLayer = Int(CGWindowLevelForKey(.popUpMenuWindow))
        return info.compactMap { w in
            guard (w[kCGWindowIsOnscreen as String] as? Bool) == true,
                  (w[kCGWindowOwnerPID as String] as? pid_t) == pid,
                  let layer = w[kCGWindowLayer as String] as? Int, layer >= 0, layer <= maxLayer,
                  ((w[kCGWindowAlpha as String] as? Double) ?? 1.0) > 0,
                  let id = w[kCGWindowNumber as String] as? CGWindowID,
                  let bounds = w[kCGWindowBounds as String] as? NSDictionary,
                  let frame = CGRect(dictionaryRepresentation: bounds),
                  frame.width >= 1, frame.height >= 1
            else { return nil }
            return (id, frame)
        }
    }

    private static func windows(pid: pid_t, pressed: CGWindowID? = nil) -> [Window] {
        // Keep checking the live bounds while dragging, without enumerating
        // every app's windows for each intermediate point.
        let options: CGWindowListOption = pressed == nil ? [.optionOnScreenOnly, .excludeDesktopElements] : [.optionIncludingWindow]
        guard let info = CGWindowListCopyWindowInfo(options, pressed ?? kCGNullWindowID) as? [[String: Any]] else {
            return []
        }
        return matchingWindows(from: info, pid: pid)
    }

    public static func windowID(pid: pid_t, at p: CGPoint) -> CGWindowID? {
        windows(pid: pid).first { $0.frame.contains(p) }?.id
    }

    func processMouse(_ e: OSEvent, pid: pid_t, point: CGPoint, windows: [Window],
                      expectedWindow: Window? = nil) throws -> CGEvent {
        let continuing = e.kind == .mouseDrag || e.kind == .mouseUp
        let (press, eventNum): ((id: CGWindowID, number: Int)?, Int) = stateLock.withLock {
            let p = continuing ? presses[pid] : nil
            if e.kind == .mouseUp { presses[pid] = nil }
            if e.kind == .mouseDown { nextNumber = nextNumber % 32767 + 1 }
            return (p, p?.number ?? nextNumber)
        }
        guard let window = windows.first(where: { w in
            if continuing { return w.id == press?.id }
            return w.frame.contains(point)
        }) else { throw PostError.createFailed("target window") }

        if let expectedWindow, window.id != expectedWindow.id || window.frame != expectedWindow.frame {
            throw PostError.createFailed("changed target window")
        }
        // For a foreign window AppKit flips the input around the main display.
        // The receiving process interprets the resulting Quartz point relative
        // to the window's top left. Setting cgEvent.location loses that binding.
        let location = CGPoint(x: point.x - window.frame.minX,
                               y: CGDisplayBounds(CGMainDisplayID()).height - (point.y - window.frame.minY))
        let mouse = mouseType(e)
        guard let type = NSEvent.EventType(rawValue: UInt(mouse.type.rawValue)),
              let event = NSEvent.mouseEvent(with: type, location: location, modifierFlags: [],
                  timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: Int(window.id), context: nil,
                  eventNumber: eventNum, clickCount: e.clickState,
                  pressure: e.kind == .mouseDown || e.kind == .mouseDrag ? 1 : 0)?.cgEvent
        else { throw PostError.createFailed(e.kind.rawValue) }
        event.setIntegerValueField(.mouseEventButtonNumber, value: Int64(mouse.button.rawValue))
        event.setIntegerValueField(.mouseEventWindowUnderMousePointer, value: Int64(window.id))
        event.setIntegerValueField(.mouseEventWindowUnderMousePointerThatCanHandleThisEvent, value: Int64(window.id))
        tag(event, flags: e.flags)
        if e.kind == .mouseDrag { event.flags.insert(.maskNonCoalesced) }
        if e.kind == .mouseDown {
            stateLock.withLock { presses[pid] = (window.id, eventNum) }
        }
        return event
    }

    func tag(_ ev: CGEvent, flags: UInt64) {
        ev.setIntegerValueField(.eventSourceUserData, value: StarDive.eventTag)
        ev.flags = CGEventFlags(rawValue: flags)
    }

    func deliver(_ ev: CGEvent, _ target: PostTarget) {
        switch target {
        case .system: ev.post(tap: .cghidEventTap)
        case .process(let pid): ev.postToPid(pid)
        }
    }

    func mouseTypes(_ b: MouseButton) -> (down: CGEventType, up: CGEventType, drag: CGEventType, cg: CGMouseButton) {
        switch b {
        case .left: return (.leftMouseDown, .leftMouseUp, .leftMouseDragged, .left)
        case .right: return (.rightMouseDown, .rightMouseUp, .rightMouseDragged, .right)
        case .middle: return (.otherMouseDown, .otherMouseUp, .otherMouseDragged, .center)
        }
    }

    private func mouseType(_ e: OSEvent) -> (type: CGEventType, button: CGMouseButton) {
        let t = mouseTypes(e.button)
        switch e.kind {
        case .mouseMove: return (.mouseMoved, t.cg)
        case .mouseDown: return (t.down, t.cg)
        case .mouseUp: return (t.up, t.cg)
        default: return (t.drag, t.cg)
        }
    }

    func currentPoint(_ target: PostTarget) -> CGPoint {
        if let p = stateLock.withLock({ lastPoint[target] }) { return p }
        return CGEvent(source: nil)?.location ?? .zero
    }

    private var downStrokes: [String: KeyStroke] = [:]

    public func post(_ e: OSEvent, to target: PostTarget) throws {
        // CGEvent.post and postToPid return void even when TCC drops the
        // event. Never acknowledge that case. Still try to release held input.
        if e.kind != .sleep && e.kind != .keyUp && e.kind != .mouseUp && !hasPostAccess() {
            throw PostError.noPostAccess
        }
        let point = (e.x != nil && e.y != nil) ? CGPoint(x: e.x!, y: e.y!) : currentPoint(target)
        switch e.kind {
        case .sleep:
            if e.ms > 0 { usleep(useconds_t(e.ms) * 1000) }
        case .mouseMove, .mouseDown, .mouseUp, .mouseDrag:
            let ev: CGEvent
            switch target {
            case .process(let pid):
                let (pressed, priorClick) = stateLock.withLock {
                    (e.kind == .mouseDrag || e.kind == .mouseUp ? presses[pid]?.id : nil, clickWindow)
                }
                let windows = Self.windows(pid: pid, pressed: pressed)
                var expected: Window?
                if e.kind == .mouseDown && e.clickState > 1 {
                    guard let first = priorClick, first.pid == pid, first.point == point, first.button == e.button else {
                        throw PostError.createFailed("changed click target")
                    }
                    expected = first.window
                }
                ev = try processMouse(e, pid: pid, point: point, windows: windows, expectedWindow: expected)
                stateLock.withLock {
                    if e.kind == .mouseMove || e.kind == .mouseDrag { clickWindow = nil }
                    if e.kind == .mouseDown, let window = windows.first(where: { $0.id == presses[pid]?.id }) {
                        clickWindow = (pid, window, point, e.button)
                    }
                }
            case .system:
                let mouse = mouseType(e)
                guard let event = CGEvent(mouseEventSource: source, mouseType: mouse.type, mouseCursorPosition: point, mouseButton: mouse.button) else {
                    throw PostError.createFailed(e.kind.rawValue)
                }
                if e.kind == .mouseDown || e.kind == .mouseUp {
                    event.setIntegerValueField(.mouseEventClickState, value: Int64(e.clickState))
                }
                tag(event, flags: e.flags)
                ev = event
            }
            deliver(ev, target)
            stateLock.withLock { lastPoint[target] = point }
        case .keyDown, .keyUp:
            // Character keys follow the user's layout (AZERTY code 0 is "q").
            guard let key = e.key else { throw PostError.createFailed(e.kind.rawValue) }
            let cached = stateLock.withLock { downStrokes[key] }
            guard let stroke = cached ?? KeyboardLayout.shared.resolveStroke(key),
                let ev = CGEvent(keyboardEventSource: source, virtualKey: CGKeyCode(stroke.code), keyDown: e.kind == .keyDown)
            else { throw PostError.createFailed(e.kind.rawValue) }
            tag(ev, flags: e.flags | stroke.flags)
            deliver(ev, target)
            stateLock.withLock { downStrokes[key] = e.kind == .keyDown ? stroke : nil }
        case .unicode:
            let units = Array((e.text ?? "").utf16)
            for down in [true, false] {
                guard let ev = CGEvent(keyboardEventSource: source, virtualKey: 0, keyDown: down) else {
                    throw PostError.createFailed("unicode")
                }
                units.withUnsafeBufferPointer { ev.keyboardSetUnicodeString(stringLength: units.count, unicodeString: $0.baseAddress) }
                tag(ev, flags: e.flags)
                deliver(ev, target)
            }
        case .scroll:
            guard let ev = CGEvent(scrollWheelEvent2Source: source, units: .line, wheelCount: 2, wheel1: Int32(e.dy), wheel2: Int32(e.dx), wheel3: 0) else {
                throw PostError.createFailed("scroll")
            }
            ev.location = point
            if case .process(let pid) = target {
                guard let window = Self.windows(pid: pid).first(where: { $0.frame.contains(point) }) else {
                    throw PostError.createFailed("target window")
                }
                ev.setIntegerValueField(.mouseEventWindowUnderMousePointer, value: Int64(window.id))
                ev.setIntegerValueField(.mouseEventWindowUnderMousePointerThatCanHandleThisEvent, value: Int64(window.id))
            }
            tag(ev, flags: e.flags)
            deliver(ev, target)
        }
    }
}
