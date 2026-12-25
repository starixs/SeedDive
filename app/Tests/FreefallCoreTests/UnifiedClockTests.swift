import Darwin
import Foundation
import Testing
@testable import FreefallCore

@Suite("Unified Monotonic Clock (Lane B Step 1)")
struct UnifiedClockTests {
    @Test("128-bit hostTicks conversion is exact on Apple Silicon (125/3) and Intel (1/1)")
    func exactHostTicksConversion() {
        // Intel 1:1
        #expect(SessionClock.hostTicksToUptimeNanos(0, numer: 1, denom: 1) == 0)
        #expect(SessionClock.hostTicksToUptimeNanos(1_234_567_890, numer: 1, denom: 1) == 1_234_567_890)

        // Apple Silicon 24 MHz (125 / 3 ns per tick): 24,000,000 ticks == 1,000,000,000 ns exactly.
        #expect(SessionClock.hostTicksToUptimeNanos(24_000_000, numer: 125, denom: 3) == 1_000_000_000)

        // Long uptime (~1000 days on Apple Silicon): Double loses precision here, 128-bit stays exact.
        let thousandDaysSec: UInt64 = 1000 * 86_400
        let ticks = thousandDaysSec * 24_000_000 + 3 // +3 ticks == +125 ns exactly
        let expectedNanos = thousandDaysSec * 1_000_000_000 + 125
        #expect(SessionClock.hostTicksToUptimeNanos(ticks, numer: 125, denom: 3) == expectedNanos)

        // Rounding to nearest nanosecond for fractional ticks: 1 * 125 / 3 = 41.666... -> 42
        #expect(SessionClock.hostTicksToUptimeNanos(1, numer: 125, denom: 3) == 42)
        // 2 * 125 / 3 = 83.333... -> 83
        #expect(SessionClock.hostTicksToUptimeNanos(2, numer: 125, denom: 3) == 83)

        // Invalid denominator or overflow returns nil instead of trapping.
        #expect(SessionClock.hostTicksToUptimeNanos(100, numer: 125, denom: 0) == nil)
        #expect(SessionClock.hostTicksToUptimeNanos(UInt64.max, numer: 125, denom: 3) == nil)
    }

    @Test("Injectable monotonic clock reports non-negative time and zero drift")
    func injectableMonotonicClock() {
        let box = ClockBox(10_000_000_000) // 10.0 s uptime at session start
        let clock = SessionClock(uptimeNanos: { box.value })
        #expect(clock.startUptimeNanos == 10_000_000_000)
        #expect(clock.now() == 0.0)

        // Advance by 250 ms
        box.value = 10_250_000_000
        #expect(abs(clock.now() - 0.250) < 1e-9)
        #expect(abs(clock.ms(since: 0.100) - 150.0) < 1e-6)

        // Pre-start instant returns nil from at(uptimeNanos:) and clamps now() to 0.0.
        #expect(clock.at(uptimeNanos: 9_999_999_999) == nil)
        box.value = 9_500_000_000
        #expect(clock.now() == 0.0)
    }

    @Test("Capture hostTicks and CGEvent uptimeNanos share the exact same monotonic origin")
    func zeroDriftBetweenCaptureAndEventTimestamp() {
        var tb = mach_timebase_info_data_t()
        #expect(mach_timebase_info(&tb) == 0)
        let startTicks = mach_absolute_time()
        guard let startNanos = SessionClock.hostTicksToUptimeNanos(startTicks, numer: tb.numer, denom: tb.denom) else {
            Issue.record("Failed to convert current host ticks")
            return
        }
        let clock = SessionClock(startNanos: startNanos, uptimeNanos: { startNanos + 500_000_000 })
        // Capture frame at start + 100 ms (converted back via real timebase)
        let captureOffsetTicks = UInt64((100_000_000.0 * Double(tb.denom) / Double(tb.numer)).rounded())
        let captureTs = clock.at(hostTicks: startTicks + captureOffsetTicks)
        // Physical input event 5 ms later in uptime nanoseconds
        let inputTs = clock.resolveEventTime(eventTimestampNanos: startNanos + 105_000_000)
        #expect(captureTs != nil)
        if let captureTs {
            // Difference must be 5.0 ms with sub-microsecond accuracy
            #expect(abs((inputTs - captureTs) - 0.005) < 1e-4)
            #expect(captureTs < inputTs)
        }
    }

    @Test("resolveEventTime handles synthetic zero, pre-session, delayed, and future timestamps")
    func resolveEventTimeEdgeCases() {
        let box = ClockBox(5_000_000_000)
        let clock = SessionClock(uptimeNanos: { box.value })
        box.value = 5_200_000_000 // now() == 0.200 s

        // Synthetic event with timestamp 0 -> now()
        #expect(abs(clock.resolveEventTime(eventTimestampNanos: 0) - 0.200) < 1e-9)
        // Event before session start -> clamped to 0.0 (never jumped forward to now())
        #expect(clock.resolveEventTime(eventTimestampNanos: 4_900_000_000) == 0.0)
        // Delayed delivery: hardware event happened 15 ms ago -> keeps true 0.185 s timestamp
        #expect(abs(clock.resolveEventTime(eventTimestampNanos: 5_185_000_000) - 0.185) < 1e-9)
        // Bogus future timestamp -> clamped to now()
        #expect(abs(clock.resolveEventTime(eventTimestampNanos: 5_500_000_000) - 0.200) < 1e-9)
    }

    @Test("FrameHistory preserves captured instant and computes effectiveTs = min(captured, ts)")
    func frameHistoryCapturedEffectiveTs() {
        var history = FrameHistory()
        history.record(seq: 1, ts: 1.020, changedRect: nil, captured: 1.005)
        history.record(seq: 2, ts: 1.050, changedRect: [], captured: nil)
        history.record(seq: 3, ts: 1.100, changedRect: [0, 0, 10, 10], captured: 1.120) // clamped to ts

        #expect(history.effectiveTs(for: 1) == 1.005)
        #expect(history.effectiveTs(for: 2) == 1.050)
        #expect(history.effectiveTs(for: 3) == 1.100)
        #expect(history.effectiveTs(for: 99) == nil)

        // isStale uses effectiveTs (captured) rather than later encode finish ts
        var staleHistory = FrameHistory(staleMs: 100)
        staleHistory.record(seq: 1, ts: 1.080, changedRect: nil, captured: 1.000)
        staleHistory.record(seq: 2, ts: 1.120, changedRect: [0, 0, 100, 100], captured: 1.110)
        // At now=1.150: (1.150 - ts 1.080) = 70ms <= 100ms, but (1.150 - captured 1.000) = 150ms > 100ms -> stale!
        #expect(staleHistory.isStale(seq: 1, now: 1.150))
    }
}

private final class ClockBox: @unchecked Sendable {
    private let lock = NSLock()
    private var _value: UInt64
    init(_ initial: UInt64) { _value = initial }
    var value: UInt64 {
        get { lock.withLock { _value } }
        set { lock.withLock { _value = newValue } }
    }
}
