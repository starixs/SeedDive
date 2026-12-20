import AppKit
import Testing
@testable import FreefallClient
import FreefallCore

@Suite struct BackgroundMouseTests {
    let windows: [CGEventPoster.Window] = [
        (42, CGRect(x: -700, y: 100, width: 600, height: 400)),
        (43, CGRect(x: -100, y: 100, width: 600, height: 400))
    ]

    @Test func dragStaysInPressedWindowAcrossBoundary() throws {
        let poster = CGEventPoster()
        var numbers = Set<Int>()
        for (kind, x, localX) in [(OSEvent.Kind.mouseDown, -650, 50), (.mouseDrag, -80, 620), (.mouseUp, -60, 640)] {
            let event = try poster.processMouse(OSEvent(kind, flags: CGEventFlags.maskShift.rawValue),
                                               pid: 888, point: CGPoint(x: x, y: 180), windows: windows)
            let ns = try #require(NSEvent(cgEvent: event))
            #expect(ns.windowNumber == 42)
            #expect(event.location == CGPoint(x: localX, y: 80))
            #expect(event.getIntegerValueField(.eventSourceUserData) == StarDive.eventTag)
            #expect(ns.modifierFlags.contains(.shift))
            if kind == .mouseDrag { #expect(event.flags.contains(.maskNonCoalesced)) }
            numbers.insert(ns.eventNumber)
        }
        #expect(numbers.count == 1)
        let next = try poster.processMouse(OSEvent(.mouseDown, button: .right, clickState: 2),
                                           pid: 888, point: CGPoint(x: 10, y: 180), windows: windows)
        let click = try #require(NSEvent(cgEvent: next))
        #expect(click.windowNumber == 43)
        #expect(click.type == .rightMouseDown)
        #expect(click.clickCount == 2)
    }

    @Test func noFallbackToUnrelatedWindow() throws {
        let poster = CGEventPoster()
        #expect(throws: PostError.self) {
            try poster.processMouse(OSEvent(.mouseDown), pid: 888, point: .zero, windows: windows)
        }
        _ = try poster.processMouse(OSEvent(.mouseDown), pid: 888, point: CGPoint(x: -650, y: 180), windows: windows)
        #expect(throws: PostError.self) {
            try poster.processMouse(OSEvent(.mouseDrag), pid: 888, point: CGPoint(x: 10, y: 180), windows: [windows[1]])
        }
    }
}
