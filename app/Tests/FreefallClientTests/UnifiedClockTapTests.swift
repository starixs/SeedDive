import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite("Unified Clock & InputTap Alignment (Lane B Step 1)")
struct UnifiedClockTapTests {
    @Test("UserInputTap.observe(clock:) preserves hardware CGEvent.timestamp under runloop delay")
    func tapObserveUsesHardwareTimestamp() throws {
        let box = UptimeBox(100_000_000_000) // 100 s uptime
        let clock = SessionClock(uptimeNanos: { box.value })
        // Run loop wakes up 15 ms after the hardware mouse press at 100.200 s
        box.value = 100_215_000_000

        let ev = try #require(CGEvent(mouseEventSource: nil, mouseType: .leftMouseDown,
                                      mouseCursorPosition: CGPoint(x: 120, y: 240), mouseButton: .left))
        ev.timestamp = 100_200_000_000 // exact hardware timestamp: 0.200 s on SessionClock

        let observed = try #require(UserInputTap.observe(.leftMouseDown, ev, clock: clock))
        #expect(observed.kind == .mouseDown)
        #expect(abs(observed.time - 0.200) < 1e-9)

        // Synthetic event with timestamp == 0 falls back cleanly to clock.now() (0.215 s)
        ev.timestamp = 0
        let fallback = try #require(UserInputTap.observe(.leftMouseDown, ev, clock: clock))
        #expect(abs(fallback.time - 0.215) < 1e-9)
    }

    @Test("Hardware interrupt timestamp beats a frame encoded after the interrupt but captured before it")
    func captureBeforeInterruptEncodingAfterInterruptOrdering() throws {
        let box = UptimeBox(200_000_000_000)
        let clock = SessionClock(uptimeNanos: { box.value })

        // T+100 ms: SCStream captures pixels
        let capturedTs = try #require(clock.at(uptimeNanos: 200_100_000_000))
        // T+104 ms: user clicks mouse physically (hardware timestamp)
        let ev = try #require(CGEvent(mouseEventSource: nil, mouseType: .leftMouseDown,
                                      mouseCursorPosition: CGPoint(x: 50, y: 50), mouseButton: .left))
        ev.timestamp = 200_104_000_000
        // T+112 ms: JPEG encoding finishes and runloop delivers the tap event
        box.value = 200_112_000_000
        let encodeFinishedTs = clock.now()
        let interrupt = try #require(UserInputTap.observe(.leftMouseDown, ev, clock: clock))

        var history = FrameHistory()
        history.record(seq: 7, ts: encodeFinishedTs, changedRect: nil, captured: capturedTs)

        // Even though encodeFinishedTs (0.112) > interrupt.time (0.104),
        // true capture instant effectiveTs (0.100) < interrupt.time (0.104)!
        #expect(encodeFinishedTs > interrupt.time)
        #expect(try #require(history.effectiveTs(for: 7)) < interrupt.time)
    }

    @MainActor @Test("ClientSession.recordFrame stores captured instant in FrameHistory")
    func clientSessionRecordsCapturedTimestamp() {
        var config = SessionConfig()
        config.captureEnabled = false
        config.inputTap = false
        let session = ClientSession(config: config)
        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1440, heightPt: 900, scale: 2)
        let frame = CapturedFrame(
            jpeg: Data([0xFF, 0xD8, 0xFF, 0xD9]),
            seq: 42,
            ts: 1.520,
            width: 1280,
            height: 800,
            display: display,
            changedRect: nil,
            captured: 1.503
        )
        session.recordFrame(frame)
        #expect(session.history.effectiveTs(for: 42) == 1.503)
        #expect(session.history.latest?.captured == 1.503)
    }
}

private final class UptimeBox: @unchecked Sendable {
    private let lock = NSLock()
    private var _value: UInt64
    init(_ initial: UInt64) { _value = initial }
    var value: UInt64 {
        get { lock.withLock { _value } }
        set { lock.withLock { _value = newValue } }
    }
}
