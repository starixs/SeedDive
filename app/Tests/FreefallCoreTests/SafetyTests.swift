import Foundation
import Testing
@testable import FreefallCore

@Suite struct SafetyTests {
    @Test func sessionClockPlacesHostTimesOnItsOwnClock() throws {
        // ScreenCaptureKit's displayTime is in host ticks; the brain compares
        // it with a command's `at`, which is this clock.
        let start = DispatchTime.now().uptimeNanoseconds
        let clock = SessionClock(startNanos: start)
        #expect(clock.at(uptimeNanos: start + 1_500_000_000) == 1.5)
        #expect(clock.at(uptimeNanos: start - 1) == nil)
        let before = clock.now()
        let captured = try #require(clock.at(hostTicks: mach_absolute_time()))
        let after = clock.now()
        #expect(captured >= before - 0.001 && captured <= after + 0.001)
    }

    @Test func escapeTwiceWithinOneSecond() {
        var k = KillSwitch()
        let first = k.onEscape(at: 1.0)
        let second = k.onEscape(at: 1.8)
        #expect(!first)
        #expect(second)
        #expect(k.stopped)
        var k2 = KillSwitch()
        let a = k2.onEscape(at: 1.0)
        let b = k2.onEscape(at: 2.5)
        #expect(!a && !b)
        #expect(!k2.stopped)
    }

    /// Feed a sequence of inputs, return the decisions.
    func run(_ a: inout InputArbiter, _ events: [(ObservedInput, Bool)]) -> [InputArbiter.Decision] {
        events.map { a.observe($0.0, agentBusy: $0.1) }
    }

    @Test func arbiterIgnoresOwnTaggedEvents() {
        var a = InputArbiter()
        let d = run(&a, [(ObservedInput(kind: .mouseDown, userData: StarDive.eventTag, time: 1), true)])
        #expect(d == [.ignore])
        #expect(a.lastUserInput == nil)
    }

    @Test func arbiterInterruptsOnUserInputOnlyWhenBusy() {
        var a = InputArbiter()
        let d = run(&a, [
            (ObservedInput(kind: .keyDown, keyCode: 0, time: 1), false),
            (ObservedInput(kind: .keyDown, keyCode: 0, time: 2), true),
            (ObservedInput(kind: .mouseDown, time: 3), true),
            (ObservedInput(kind: .scroll, time: 4), true),
            (ObservedInput(kind: .keyUp, keyCode: 0, time: 5), true),
        ])
        #expect(d == [.ignore, .interrupt, .interrupt, .interrupt, .ignore])
        #expect(a.idleFor(now: 6) == 1)
    }

    // Karabiner-Elements posts untagged flagsChanged events that repeat the
    // current modifier state when the frontmost app changes (#371).
    @Test func flagsChangedWithoutAStateChangeDoesNotInterrupt() {
        let shift: UInt64 = 0x20000
        var a = InputArbiter()
        let d = run(&a, [
            (ObservedInput(kind: .flagsChanged, time: 1, flags: 0), true),
            (ObservedInput(kind: .flagsChanged, time: 1.1, flags: 0), true),
            (ObservedInput(kind: .flagsChanged, time: 2, flags: shift), false),
            (ObservedInput(kind: .flagsChanged, time: 3, flags: shift), true),
        ])
        #expect(d == [.ignore, .ignore, .ignore, .ignore])
        #expect(a.idleFor(now: 3) == 1)
        // A real key still takes over after the noise.
        #expect(a.observe(ObservedInput(kind: .keyDown, keyCode: 0, time: 4), agentBusy: true) == .interrupt)
    }

    @Test func realModifierPressOrReleaseStillTakesOver() {
        let shift: UInt64 = 0x20000, command: UInt64 = 0x100000
        var a = InputArbiter()
        let d = run(&a, [
            (ObservedInput(kind: .flagsChanged, time: 1, flags: shift), true),          // press shift
            (ObservedInput(kind: .flagsChanged, time: 2, flags: shift | command), true), // add command while holding shift
            (ObservedInput(kind: .flagsChanged, time: 3, flags: shift), true),          // release command
            (ObservedInput(kind: .flagsChanged, time: 4, flags: 0), true),              // release shift
        ])
        #expect(d == [.interrupt, .interrupt, .interrupt, .interrupt])
    }

    @Test func modifierHeldBeforeTheRunThenReleasedTakesOver() {
        let option: UInt64 = 0x80000
        var a = InputArbiter()
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 1, flags: option), agentBusy: false) == .ignore)
        // A remapper repeating the held state mid-run is not a takeover.
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 2, flags: option), agentBusy: true) == .ignore)
        // Letting go of the key is.
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 3, flags: 0), agentBusy: true) == .interrupt)
    }

    @Test func ownTaggedModifierEventsDoNotMoveTheKnownState() {
        let command: UInt64 = 0x100000
        var a = InputArbiter()
        #expect(a.observe(ObservedInput(kind: .flagsChanged, userData: StarDive.eventTag, time: 1, flags: command), agentBusy: true) == .ignore)
        #expect(a.lastFlags == 0)
        // An untagged event that repeats the state before ours is still no change.
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 2, flags: 0), agentBusy: true) == .ignore)
        // The user pressing command is a change.
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 3, flags: command), agentBusy: true) == .interrupt)
    }

    @Test func flagsChangedWithoutKnownStateStillInterrupts() {
        var a = InputArbiter()
        #expect(a.observe(ObservedInput(kind: .flagsChanged, time: 1), agentBusy: true) == .interrupt)
    }

    @Test func smallMouseJitterDoesNotInterrupt() {
        var a = InputArbiter()
        let d = run(&a, [
            (ObservedInput(kind: .mouseMove, time: 1.0), true),
            (ObservedInput(kind: .mouseMove, time: 1.5), true),
            (ObservedInput(kind: .mouseMove, time: 1.55), true),
            (ObservedInput(kind: .mouseMove, time: 1.6), true),
        ])
        #expect(d == [.ignore, .ignore, .ignore, .interrupt])
    }

    @Test func escapeTwiceKillsEvenWhenIdle() {
        var a = InputArbiter()
        let esc = Keys.escapeKeyCode
        let d = run(&a, [
            (ObservedInput(kind: .keyDown, keyCode: esc, time: 1.0), false),
            (ObservedInput(kind: .keyDown, keyCode: esc, time: 1.4), false),
        ])
        #expect(d == [.ignore, .killAll])
    }

    @Test func staleTargets() {
        var h = FrameHistory(staleMs: 1500)
        h.record(seq: 1, ts: 0.0, changedRect: nil)
        h.record(seq: 2, ts: 1.0, changedRect: [0, 0, 100, 100])
        // young command: never stale
        #expect(!h.isStale(seq: 1, now: 1.0))
        // old, and the screen changed since: stale
        #expect(h.isStale(seq: 1, now: 2.0))
        // old, but the change is far from the target: still fresh
        #expect(!h.isStale(seq: 1, now: 2.0, point: (900, 700)))
        #expect(h.isStale(seq: 1, now: 2.0, point: (120, 120)))
        // newest frame, nothing changed since
        #expect(!h.isStale(seq: 2, now: 9.0))
        // explicit seq absent from non-empty history fails closed; nil seq still passes
        #expect(h.isStale(seq: 99, now: 9.0))
        #expect(!h.isStale(seq: nil, now: 9.0))
    }

    @Test func heartbeatsNeverMakeACommandStale() {
        var h = FrameHistory(staleMs: 1500)
        h.record(seq: 1, ts: 0.0, changedRect: [0, 0, 872, 576])
        h.record(seq: 2, ts: 1.0, changedRect: [])  // heartbeat: same picture
        h.record(seq: 3, ts: 2.0, changedRect: [])
        #expect(!h.isStale(seq: 1, now: 3.0, point: (100, 100)))
        h.record(seq: 4, ts: 2.5, changedRect: nil)  // unknown region still counts
        #expect(h.isStale(seq: 1, now: 3.0, point: (100, 100)))
    }

    @Test func lumaGridIgnoresUnrelatedCornerBoundingBoxExpansion() {
        var h = FrameHistory(staleMs: 1500)
        let cols = 256, rows = 160, w = 1280, hPx = 800
        let base = [UInt8](repeating: 200, count: cols * rows)
        var corners = base
        // Top-left menu bar and bottom-right status indicator change at once,
        // inflating changedRect across the entire display while the center is untouched.
        corners[1 * cols + 2] = 40
        corners[155 * cols + 250] = 40
        h.record(seq: 1, ts: 0.0, changedRect: [0, 0, w, hPx],
                 grid: FrameLumaGrid(cols: cols, rows: rows, width: w, height: hPx, samples: base))
        h.record(seq: 2, ts: 1.0, changedRect: [10, 5, 1245, 775],
                 grid: FrameLumaGrid(cols: cols, rows: rows, width: w, height: hPx, samples: corners))
        #expect(!h.isStale(seq: 1, now: 2.5, point: (640, 400)))
        // Heartbeats keep the latest grid without falsely marking unchanged points stale.
        h.record(seq: 3, ts: 2.0, changedRect: [])
        #expect(!h.isStale(seq: 1, now: 3.5, point: (640, 400)))
    }

    @Test func caretExceptionStopsAtFiveCellsInOneColumn() {
        let cells = 2 * 6
        for planes in [1, 3] {
            let zero = [UInt8](repeating: 0, count: cells * planes)
            let base = FrameLumaGrid(cols: 2, rows: 6, width: 2, height: 6, samples: zero)
            func changed(_ indices: [Int], allowCaret: Bool = true) -> Bool {
                var samples = zero
                for (index, cell) in indices.enumerated() {
                    samples[(index % planes) * cells + cell] = 17
                }
                let next = FrameLumaGrid(cols: 2, rows: 6, width: 2, height: 6, samples: samples)
                return base.targetChanged(comparedTo: next, around: (0, 2), allowCaretBlink: allowCaret)
            }
            #expect(!changed([]))
            #expect(!changed([0, 2, 4, 6, 8]))
            #expect(changed([0, 2, 4, 6, 8, 10]))
            #expect(changed([0, 11]))
            #expect(changed([1], allowCaret: false))
        }
    }

    @Test func lumaGridAllowsBlinkingCaretButCatchesRealTargetChange() {
        var h = FrameHistory(staleMs: 1500)
        let cols = 256, rows = 160, w = 1280, hPx = 800
        let base = [UInt8](repeating: 240, count: cols * rows)
        var caret = base
        // Single vertical column (1-2px blinking caret) right at (640, 400) -> col 128, rows 79..82
        for r in 79...82 { caret[r * cols + 128] = 30 }
        h.record(seq: 1, ts: 0.0, changedRect: [0, 0, w, hPx],
                 grid: FrameLumaGrid(cols: cols, rows: rows, width: w, height: hPx, samples: base))
        h.record(seq: 2, ts: 0.5, changedRect: [640, 395, 5, 20],
                 grid: FrameLumaGrid(cols: cols, rows: rows, width: w, height: hPx, samples: caret))
        // Caret on in latest frame: still safe to click.
        #expect(!h.isStale(seq: 1, now: 2.5, point: (640, 400)))
        // Caret blinked back off in latest frame: intermediate frame must not falsely stale it.
        h.record(seq: 3, ts: 1.0, changedRect: [640, 395, 5, 20],
                 grid: FrameLumaGrid(cols: cols, rows: rows, width: w, height: hPx, samples: base))
        #expect(!h.isStale(seq: 1, now: 2.5, point: (640, 400)))

        // Real UI change (e.g. popup/button replacing target, 4x4 cells): MUST be stale.
        var popup = base
        for r in 78...81 { for c in 126...129 { popup[r * cols + c] = 50 } }
        h.record(seq: 4, ts: 1.5, changedRect: [630, 390, 20, 20],
                 grid: FrameLumaGrid(cols: cols, rows: rows, width: w, height: hPx, samples: popup))
        #expect(h.isStale(seq: 1, now: 2.5, point: (640, 400)))

        // Unknown changedRect (nil) still forces stale for safety.
        h.record(seq: 5, ts: 2.0, changedRect: nil,
                 grid: FrameLumaGrid(cols: cols, rows: rows, width: w, height: hPx, samples: base))
        #expect(h.isStale(seq: 3, now: 3.5, point: (640, 400)))
    }

    @Test func colorPlaneGridHandlesThreePlanesAndCatchesHueFlip() {
        var h = FrameHistory(staleMs: 1500)
        let cols = 256, rows = 160, w = 1280, hPx = 800, cells = cols * rows
        // 3-plane BGRA-sampled grid matching FrameGate.grid(..., color: true)
        var base = [UInt8](repeating: 120, count: 3 * cells)
        var corner = base
        // Unrelated corners change across color planes
        corner[1 * cols + 2] = 240
        corner[2 * cells + 155 * cols + 250] = 20
        h.record(seq: 1, ts: 0.0, changedRect: [0, 0, w, hPx],
                 grid: FrameLumaGrid(cols: cols, rows: rows, width: w, height: hPx, samples: base))
        h.record(seq: 2, ts: 1.0, changedRect: [10, 5, 1245, 775],
                 grid: FrameLumaGrid(cols: cols, rows: rows, width: w, height: hPx, samples: corner))
        #expect(!h.isStale(seq: 1, now: 2.5, point: (640, 400)))

        // Single-column caret blink across color planes is still tolerated
        var caret = base
        for r in 79...82 {
            caret[r * cols + 128] = 20
            caret[cells + r * cols + 128] = 20
            caret[2 * cells + r * cols + 128] = 20
        }
        h.record(seq: 3, ts: 1.2, changedRect: [640, 395, 5, 20],
                 grid: FrameLumaGrid(cols: cols, rows: rows, width: w, height: hPx, samples: caret))
        #expect(!h.isStale(seq: 1, now: 2.5, point: (640, 400)))

        // Pure color flip on one plane (e.g. red -> green status button, 3x3 cells) is caught
        var hueFlip = base
        for r in 79...81 {
            for c in 127...129 {
                hueFlip[cells + r * cols + c] = 220
                hueFlip[2 * cells + r * cols + c] = 20
            }
        }
        h.record(seq: 4, ts: 1.5, changedRect: [635, 395, 15, 15],
                 grid: FrameLumaGrid(cols: cols, rows: rows, width: w, height: hPx, samples: hueFlip))
        #expect(h.isStale(seq: 1, now: 2.5, point: (640, 400)))
    }
}
