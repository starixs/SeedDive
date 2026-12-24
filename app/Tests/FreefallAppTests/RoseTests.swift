import AppKit
import SwiftUI
import Testing
@testable import FreefallClient
import FreefallCore
@testable import FreefallApp

struct RoseTests {
    private let motion = IslandMotion()

    @Test func eachLapIsEvenlyResampledAndInsideTheMark() {
        for signal in [IslandSignal.thinking, .working, .waiting, .listening] {
            let curve = RosePath.curve(signal, motion: motion)
            let points = curve.points
            #expect(points.count == 240)
            let chords = points.indices.map { i in
                let a = points[i], b = points[(i + 1) % points.count]
                return hypot(a.x - b.x, a.y - b.y)
            }
            #expect(chords.allSatisfy { $0 > 0 && $0 <= curve.length / 240 + 0.00001 })
            #expect(chords.reduce(0, +) > 0.995 * curve.length)
            #expect(points.allSatisfy { hypot($0.x - 32, $0.y - 32) <= 26.00001 })
        }
    }

    @Test func everyTransitionCanBeInterruptedWithoutTeleportingTheHead() {
        for a in IslandSignal.allCases where a != .idle {
            for b in IslandSignal.allCases where b != a && b != .idle {
                let clock = RoseClock()
                func sample(_ s: IslandSignal, _ t: Double) -> RoseFrame {
                    clock.frame(signal: s, at: t, level: 5, motion: motion)
                }
                _ = sample(a, 0)
                let before = sample(a, 1.2)
                let after = sample(b, 1.2)
                #expect(before.position(before.head) == after.position(after.head))
                #expect(before.angle == after.angle && before.ink == after.ink)
                let midway = sample(b, 1.45)
                let next = sample(.working, 1.45)
                #expect(midway.points == next.points && midway.head == next.head)
                #expect(sample(.working, 2.2).points.allSatisfy { hypot($0.x - 32, $0.y - 32) <= 26.00001 })
            }
        }
    }

    @Test func openingUsesBrandThenAudioAndReducedMotionIsStill() {
        let clock = RoseClock()
        let first = clock.frame(signal: .waking, at: 0, level: nil, motion: motion)
        #expect(first.seedOpacity == 1 && first.ink == 0 && first.points == RosePath.seed)
        let puff = clock.frame(signal: .waking, at: 0.35, level: nil, motion: motion)
        #expect(puff.scatter > 4 && puff.seedOpacity == 0)
        var peak = 0.0
        for i in 1...180 {
            let sample = clock.frame(signal: .listening, at: 0.35 + Double(i) / 60, level: 5, motion: motion)
            for p in sample.points { peak = max(peak, hypot(p.x - 32, p.y - 32)) }
            if i == 180 { #expect(sample.pulse > 0.9 && sample.scatter == 0) }
        }
        #expect(peak <= 26.00001)
        for signal in IslandSignal.allCases where signal != .idle {
            let a = clock.frame(signal: signal, at: 4, level: 0, motion: motion, still: true)
            let b = clock.frame(signal: signal, at: 6, level: 5, motion: motion, still: true)
            #expect(a.head == b.head && a.points == b.points && b.shake == 0 && b.scatter == 0)
            if signal.terminal { #expect(b.written == 1 && b.ink == 0) }
        }
    }

    @Test func completionAndFailureAreDrawnOnceThenGiveTheMicBack() {
        for signal in [IslandSignal.done, .error] {
            let clock = RoseClock()
            func sample(_ s: IslandSignal, _ t: Double) -> RoseFrame {
                clock.frame(signal: s, at: t, level: nil, motion: motion)
            }
            _ = sample(.thinking, 0)
            _ = sample(.thinking, 1)
            let start = sample(signal, 1)
            #expect(start.ink == 1 && start.written == 0)
            let partial = sample(signal, 1.32)
            #expect(partial.ink == 0 && partial.written > 0 && partial.written < 1)
            let written = sample(signal, 1.6)
            #expect(written.written == 1 && (written.shake != 0) == (signal == .error))
            #expect(sample(signal, 2.2).shake == 0)
            #expect(sample(.listening, 2.2).markOpacity == 1)
            let returned = sample(.listening, 2.5)
            #expect(returned.markOpacity == 0 && returned.ink == 1)
        }
    }

    @MainActor @Test func eventDrivenTurnDistinguishesWorkingApprovalStepFailureQuestionAndDone() async throws {
        _ = NSApplication.shared
        let state = onboardingState()
        state.onboarded = true
        state.quietSessions = true
        state.companion.memoryEnabled = false
        state.status = .connected
        state.tasks = []
        state.brainSession = "rose"
        state.live = true
        state.liveReady = true
        let client = ClientSession(config: SessionConfig())
        state.session = client
        state.wire(client)
        let island = IslandSession(state: state)
        func signal() -> IslandSignal {
            island.refresh()
            return island.signal
        }
        func task(_ id: String, _ phase: String, question: Bool? = nil) {
            let previous = HistoryStore.enabled
            HistoryStore.enabled = false
            defer { HistoryStore.enabled = previous }
            client.events.task(TaskUpdated(taskID: id, state: phase, title: "Example", needsInput: question))
        }
        #expect(signal() == .waiting)
        state.micBars = 0
        #expect(signal() == .listening)
        task("1", "active")
        #expect(signal() == .thinking)
        let command = WireCommand(cmdID: "cmd", line: "click 1 1", mode: "dry-run")
        client.events.commandBegan(command)
        #expect(signal() == .working)
        state.overlay.model.requestConfirm(id: "test", summary: "Allow?", countdown: 10)
        #expect(signal() == .waiting && island.phase == .approval)
        state.decline(try #require(state.pendingDecision))
        let previous = HistoryStore.enabled
        HistoryStore.enabled = false
        client.events.commandDone(command, ExecOutcome(ok: false, error: "miss", via: "none"))
        HistoryStore.enabled = previous
        #expect(signal() == .error && state.current != nil)
        client.events.label(LabelUpdated(label: "Thinking"))
        #expect(signal() == .error)
        try await Task.sleep(for: .milliseconds(1250))
        #expect(signal() == .thinking)
        client.events.say("Which one?")
        task("1", "done", question: true)
        client.events.label(LabelUpdated(label: "Listening"))
        #expect(signal() == .waiting && state.tasks.first?.historySignal == .waiting)
        task("2", "active")
        #expect(signal() == .thinking)
        task("2", "done")
        #expect(signal() == .done && state.tasks.first?.historySignal == .done)
        #expect(island.completionSignal == .done && island.completion.isEmpty && state.live)
        try await Task.sleep(for: .milliseconds(1070))
        #expect(signal() == .listening && state.live)
        task("3", "active")
        #expect(signal() == .thinking)
        task("3", "stopped")
        #expect(signal() == .listening && state.tasks.first?.historySignal == .idle)
        state.answer = nil
        state.live = false
        #expect(signal() == .idle && island.phase != .finished)
    }

    @Test func pausingMorphsRingBackToSeedMarkAndResumingBloomsOut() {
        let clock = RoseClock()
        _ = clock.frame(signal: .listening, at: 0, level: 3, motion: motion)
        let active = clock.frame(signal: .listening, at: 1.0, level: 3, motion: motion)
        #expect(active.ink == 1 && active.seedOpacity == 0)

        let pauseStart = clock.frame(signal: .idle, at: 1.0, level: nil, motion: motion)
        #expect(pauseStart.ink == 1 && pauseStart.seedOpacity == 0)

        // Early pause must stay a clean ring exploding into particles instead of collapsing
        // prematurely into twisted multi-contour petals that resemble .thinking.
        let earlyPause = clock.frame(signal: .idle, at: 1.0 + motion.morph * 0.25, level: nil, motion: motion)
        let earlyDrift = zip(active.points, earlyPause.points)
            .map { hypot($0.x - $1.x, $0.y - $1.y) }
            .reduce(0, +) / Double(active.points.count)
        #expect(earlyDrift < 1.5)
        #expect(earlyPause.seedOpacity == 0 && earlyPause.scatter > 3)

        // Mid pause mirrors Resume's full 5pt particle burst.
        let midPause = clock.frame(signal: .idle, at: 1.0 + motion.morph * 0.5, level: nil, motion: motion)
        #expect(midPause.scatter > 4.5)

        // Late pause cross-fades the dissolving ring/particles cleanly into the SeedMark.
        let latePause = clock.frame(signal: .idle, at: 1.0 + motion.morph * 0.78, level: nil, motion: motion)
        #expect(latePause.ink > 0 && latePause.ink < 1)
        #expect(latePause.seedOpacity > 0 && latePause.seedOpacity < 1)
        #expect(latePause.trail < active.trail)

        let settledPause = clock.frame(signal: .idle, at: 1.0 + motion.morph + 0.1, level: nil, motion: motion)
        #expect(settledPause.ink == 0 && settledPause.seedOpacity == 1 && settledPause.scatter == 0 && settledPause.points == RosePath.seed)

        let resumeStart = clock.frame(signal: .listening, at: 3.0, level: 2, motion: motion)
        #expect(resumeStart.seedOpacity == 1 && resumeStart.points == RosePath.seed)
        let resumed = clock.frame(signal: .listening, at: 3.8, level: 2, motion: motion)
        #expect(resumed.seedOpacity == 0 && resumed.ink == 1)
    }

    @Test func pausingAfterSpinningWorkingUnwindsThroughShortestAngle() {
        let clock = RoseClock()
        var t = 0.0
        while t < 12.0 {
            _ = clock.frame(signal: .working, at: t, level: nil, motion: motion)
            t += 1.0 / 60.0
        }
        let pauseStart = clock.frame(signal: .idle, at: t, level: nil, motion: motion)
        #expect(abs(pauseStart.angle) <= .pi + 0.0001)
        let settled = clock.frame(signal: .idle, at: t + motion.morph + 0.1, level: nil, motion: motion)
        #expect(settled.angle == 0)
    }
}

/// Sample only the mark inside our offscreen SwiftUI view. No desktop image
/// or media session is used. A frozen TimelineView would otherwise pass math tests.
@MainActor @Test func islandRoseCanvasRespondsToTimeInTheNativePanel() async throws {
    _ = NSApplication.shared
    guard !Theme.Motion.reduce else { return }
    let state = onboardingState()
    state.status = .connected
    state.onboarded = true
    state.tasks = []
    state.live = true
    state.liveReady = true
    state.micBars = 3
    let session = IslandSession(state: state)
    session.refresh()
    try #require(session.signal == .listening)
    let view = NSHostingView(rootView: AgentIsland(session: session))
    let rect = NSRect(origin: CGPoint(x: -20000, y: -20000), size: session.size)
    let window = NSWindow(contentRect: rect, styleMask: [.borderless], backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    window.contentView = view
    window.setFrameOrigin(rect.origin)
    window.orderFrontRegardless()
    defer { window.orderOut(nil); window.contentView = nil; window.close() }
    func snapshot() throws -> Data {
        view.layoutSubtreeIfNeeded()
        let target = NSRect(x: 16, y: 14, width: 28, height: 28)
        let image = try #require(view.bitmapImageRepForCachingDisplay(in: target))
        view.cacheDisplay(in: target, to: image)
        return try #require(image.representation(using: .png, properties: [:]))
    }
    try await Task.sleep(for: .milliseconds(810))
    let first = try snapshot()
    try await Task.sleep(for: .milliseconds(230))
    let second = try snapshot()
    #expect(first != second)
}
