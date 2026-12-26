import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite struct PlanningTakeoverTests {
    @MainActor @Test func stopPendingPlanningBeforeTheFirstCommand() {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.recordInputOnly = true
        cfg.captureEnabled = false
        let session = ClientSession(config: cfg)
        session.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": "Thinking"]))
        #expect(session.inFlight == nil && session.queue.isEmpty)
        session.userInput(.interrupt)
        #expect(session.connection.sentEvents == 1)
        session.userInput(.interrupt)
        #expect(session.connection.sentEvents == 1)
        session.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": "Paused"]))
        session.handle(Envelope(type: EventType.labelUpdated, ts: 1, data: ["label": "Thinking"]))
        session.userInput(.interrupt)
        #expect(session.connection.sentEvents == 2)
    }

    @MainActor @Test func takeoverUsesTheExistingInputThresholdAndStopsLateCommands() {
        var config = SessionConfig()
        config.mode = .drive
        config.recordInputOnly = true
        let s = ClientSession(config: config)
        let tap = UserInputTap(clock: s.clock)
        tap.agentBusy = { s.acceptsTakeover }
        tap.onDecision = { d, _ in s.userInput(d) }
        s.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": "Thinking"]))
        #expect(s.acceptsTakeover)
        #expect(tap.handle(ObservedInput(kind: .keyDown, userData: StarDive.eventTag, time: 0)) == .ignore)
        for i in 0..<8 {
            tap.handle(ObservedInput(kind: .mouseMove, time: 0.01 * Double(i), x: 12 * Double(i), y: 0))
        }
        #expect(!s.acceptsTakeover && s.connection.sentEvents == 1)
        s.handle(Envelope(type: EventType.labelUpdated, ts: 1, data: ["label": "Working"]))
        s.handle(Envelope(type: EventType.commands, ts: 1,
                          data: ["cmds": [["cmd_id": "late", "line": "click 10 10", "mode": "drive"]]]))
        #expect(!s.acceptsTakeover && !s.busy && s.queue.isEmpty && s.connection.sentEvents == 1)
        s.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Paused"]))
        #expect(!s.acceptsTakeover)
        s.handle(Envelope(type: EventType.labelUpdated, ts: 3, data: ["label": "Working"]))
        #expect(s.acceptsTakeover)
    }

    @MainActor @Test func typingDuringBackgroundOrConfirmationDoesNotCancelTheTask() {
        for mode in InputMode.allCases {
            var config = SessionConfig()
            config.mode = mode
            let s = ClientSession(config: config)
            #expect(!s.acceptsTakeover)
            s.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": "Thinking"]))
            #expect(s.acceptsTakeover == (mode == .drive))
            s.handle(Envelope(type: EventType.labelUpdated, ts: 1, data: ["label": "Waiting for you"]))
            #expect(!s.acceptsTakeover)
            s.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": "Listening"]))
            #expect(!s.acceptsTakeover)
        }
    }
}

extension PlanningTakeoverTests {
    @MainActor private func seed() -> ClientSession {
        var config = SessionConfig()
        config.mode = .drive
        config.recordInputOnly = true
        config.captureEnabled = false
        let s = ClientSession(config: config)
        let d = PointerDispatchTests.display
        let ep = ScreenEndpoint(id: d.id, rect: CGRect(x: d.x, y: d.y, width: d.widthPt, height: d.heightPt), scale: d.scale)
        s.inventory = { DisplayTopology([ep], main: ep.id) }
        s.startLive(provider: LiveProviders.seedRealtime)
        s.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": .string(LiveProviders.seedRealtime)]))
        s.handle(Envelope(type: EventType.liveActivity, ts: 1, data: ["who": "agent", "active": true]))
        return s
    }

    @MainActor @Test func seedCorrectionDropsPendingInputWithoutStoppingPlayback() {
        final class Output: LiveVoiceOutput {
            var queued = [Data]()
            func play(_ pcm: Data) { queued.append(pcm) }
            func flush() { queued.removeAll() }
        }
        let s = seed()
        let output = Output()
        s.voice = output
        s.speakLive = true
        let pcm = MediaFrame(kind: .voice, ts: 1, seq: 1, payload: Data(count: 480))
        s.receiveMedia(pcm)
        s.handle(Envelope(type: EventType.commands, ts: 1, data: ["cmds": [
            ["cmd_id": "delay", "mode": "drive", "line": "wait 500"],
            ["cmd_id": "old", "mode": "drive", "line": "click 1 1"]
        ]]))
        #expect(s.inputUnfinished)
        s.handle(Envelope(type: EventType.liveActivity, ts: 2, data: [
            "who": "agent", "active": true, "cancel_actions": true
        ]))
        s.receiveMedia(pcm)
        #expect(!s.inputUnfinished && output.queued.count == 2)
        s.handle(Envelope(type: EventType.liveActivity, ts: 3, data: [
            "who": "agent", "active": false, "interrupted": true
        ]))
        #expect(output.queued.isEmpty)
    }

    @MainActor @Test func seedTakeoverFencesLateReplyUntilNextAgentStart() {
        final class Output: LiveVoiceOutput {
            var queued = [Data]()
            func play(_ pcm: Data) { queued.append(pcm) }
            func flush() { queued.removeAll() }
        }
        let s = seed()
        let output = Output()
        s.voice = output
        s.speakLive = true
        var heard = [String]()
        s.events.liveTranscript = { heard.append($0.text) }
        let pcm = MediaFrame(kind: .voice, ts: 1, seq: 1, payload: Data(count: 48000))
        let caption = Envelope(type: EventType.liveTranscript, ts: 2, data: ["role": "agent", "text": "hello", "final": true])
        #expect(s.acceptsTakeover)
        s.receiveMedia(pcm)
        #expect(output.queued.count == 1)
        s.handle(Envelope(type: EventType.liveActivity, ts: 2, data: ["who": "agent", "active": false]))
        #expect(s.acceptsTakeover)
        var nacks = [InputNack]()
        s.connection.sentTap = { event in
            if event.type == EventType.inputNack, let nack = try? event.payload(InputNack.self) { nacks.append(nack) }
        }
        let before = s.connection.sentEvents
        s.userInput(.interrupt)
        s.userInput(.interrupt)
        #expect(s.connection.sentEvents == before + 1)
        #expect(nacks.first?.scope == .userInput && nacks.first?.cmd_ids == [])
        for label in ["Listening", "Paused"] {
            s.handle(Envelope(type: EventType.labelUpdated, ts: 2, data: ["label": .string(label)]))
        }
        s.handle(Envelope(type: EventType.liveActivity, ts: 2, data: ["who": "user", "active": true]))
        s.handle(Envelope(type: EventType.liveActivity, ts: 2, data: ["who": "agent", "active": true]))
        s.receiveMedia(pcm)
        s.handle(caption)
        s.handle(Envelope(type: EventType.commands, ts: 2, data: ["cmds": [["cmd_id": "late", "line": "wait 500", "mode": "drive"]]]))
        #expect(!s.inputUnfinished && output.queued.isEmpty && heard.isEmpty)
        s.handle(Envelope(type: EventType.liveActivity, ts: 2, data: ["who": "agent", "active": false, "interrupted": true]))
        s.handle(Envelope(type: EventType.liveActivity, ts: 3, data: ["who": "agent", "active": true]))
        s.receiveMedia(pcm)
        s.handle(caption)
        #expect(output.queued.count == 1 && heard == ["hello"])
        s.handle(Envelope(type: EventType.commands, ts: 3, data: ["cmds": [["cmd_id": "new", "mode": "drive", "line": "wait 500"], ["cmd_id": "next", "mode": "drive", "line": "click 1 1"]]]))
        #expect(s.inputUnfinished)
        s.userInput(.interrupt)
        #expect(!s.inputUnfinished && output.queued.isEmpty)
        #expect(nacks.last?.cmd_ids == ["new", "next"])
        s.stopLive()
        s.handle(Envelope(type: EventType.liveState, ts: 4, data: ["on": false, "provider": .string(LiveProviders.seedRealtime)]))
        s.handle(Envelope(type: EventType.labelUpdated, ts: 5, data: ["label": "Thinking"]))
        #expect(s.acceptsTakeover)
    }

    @MainActor @Test(arguments: [false, true])
    func seedManualTaskNeedsAnOrderedBoundaryAfterInterruption(insert: Bool) {
        let s = seed()
        s.handle(Envelope(type: EventType.liveActivity, ts: 2, data: [
            "who": "agent", "active": false, "interrupted": true
        ]))
        let manual = Envelope(type: EventType.liveActivity, ts: 4, data: [
            "who": "user", "active": false, "manual_input": true
        ])
        func command(_ id: String) {
            s.handle(Envelope(type: EventType.commands, ts: 3, data: ["cmds": [
                ["cmd_id": .string(id), "mode": "drive", "line": "wait 500"]
            ]]))
        }
        s.handle(manual)
        command("unsolicited")
        #expect(!s.inputUnfinished)
        let accepted = insert ? s.insertAnswer("fixture") : s.sendText("scroll down")
        #expect(accepted)
        command("old")
        #expect(!s.inputUnfinished)
        s.handle(manual)
        var heard = [String]()
        s.events.liveTranscript = { heard.append($0.text) }
        s.handle(Envelope(type: EventType.liveTranscript, ts: 5, data: ["role": "agent", "text": "late", "final": true]))
        #expect(heard.isEmpty)
        command("new")
        #expect(s.inputUnfinished)
        #expect(s.live?.provider == LiveProviders.seedRealtime)
        s.stopLive()
    }

    @MainActor @Test func seedRestartIgnoresOldActivityAndAllowsNewPlanningTakeover() {
        let s = seed()
        s.userInput(.interrupt)
        s.stopLive()
        s.startLive(provider: LiveProviders.seedRealtime)
        let activity = Envelope(type: EventType.liveActivity, ts: 1, data: ["who": "agent", "active": true])
        s.handle(activity)
        #expect(!s.acceptsTakeover)
        for on in [false, true] {
            s.handle(Envelope(type: EventType.liveState, ts: 1, data: ["on": .bool(on), "provider": .string(LiveProviders.seedRealtime)]))
        }
        s.handle(activity)
        #expect(s.acceptsTakeover)
        let before = s.connection.sentEvents
        s.userInput(.interrupt)
        #expect(s.connection.sentEvents == before + 1)
        s.close()
        #expect(!s.acceptsTakeover && !s.inputUnfinished)
    }

    @MainActor @Test func seedQueuedClickCannotCrossASharingPause() async {
        let s = seed()
        let map = Mapping(shotW: 100, shotH: 100, display: PointerDispatchTests.display)
        s.latest = map
        s.frames[1] = map
        s.history.record(seq: 1, ts: s.clock.now(), changedRect: nil)
        var replies = [CommandResult]()
        s.connection.sentTap = { event in
            if let batch = try? event.payload(CommandResults.self) { replies += batch.results }
        }
        let gate = DispatchSemaphore(value: 0)
        s.work.async { gate.wait() }
        s.handle(Envelope(type: EventType.commands, ts: 1, data: [
            "cmds": [["cmd_id": "queued", "line": "click 10 10", "frame_seq": 1, "mode": "drive"]]
        ]))
        s.framesHeld = (.noAccess, s.clock.now())
        s.framesHeld = nil
        gate.signal()
        await PointerDispatchTests().waitUntil { !replies.isEmpty }
        #expect(replies.count == 1 && replies.first?.cmd_id == "queued")
        #expect(replies.first?.error == "stale_target" && replies.first?.ok == false)
        #expect(PointerDispatchTests().recorded(s).isEmpty)
    }

    @MainActor @Test func seedClicksRequireTheirOwnCurrentSharedFrame() async {
        let s = seed()
        let map = Mapping(shotW: 100, shotH: 100, display: PointerDispatchTests.display)
        s.latest = map
        var results = [ExecOutcome]()
        s.events.commandDone = { _, out in results.append(out) }
        for (i, reason) in ["missing", "display", "geometry", "expired", "hold", "current"].enumerated() {
            let seq = UInt32(i + 1)
            s.history.record(seq: seq, ts: s.clock.now() - (reason == "expired" ? 10 : 0), changedRect: nil)
            if reason != "missing" { s.frames[seq] = map }
            if reason == "geometry" { s.frames[seq]?.shotW = 200 }
            s.framesHeld = reason == "hold" ? (.noAccess, s.clock.now()) : nil
            s.handle(Envelope(type: EventType.commands, ts: 1, data: [
                "frame_seq": .number(Double(seq)), "cmds": [["cmd_id": .string(reason), "line": "click 10 10",
                "mode": "drive", "target": ["x": 10, "y": 10, "display": reason == "display" ? 2 : 1]]]
            ]))
            await PointerDispatchTests().waitUntil { results.count > i }
            #expect(results.count == i + 1)
            if reason == "current" {
                #expect(results.last?.ok == true && results.last?.planned.contains { $0.kind == .mouseDown } == true)
            } else {
                #expect(results.last?.error == "stale_target", Comment(rawValue: reason))
            }
        }
    }
}

extension PlanningTakeoverTests {
    @Test func backgroundPixelsUseOnlyTheBoundProcess() {
        let poster = RecordingPoster()
        let executor = Executor(mode: .background, targetApp: "Canvas", poster: poster)
        let bound = ProcessIdentity(pid: 2147483647, startSec: 1, startUsec: 0)
        executor.boundTarget = { bound }
        executor.targetAlive = { $0 == bound }
        let map = Mapping(shotW: 1512, shotH: 982, display: PointerDispatchTests.display)
        let click = Command.click(x: 30, y: 45, button: .left, count: 1)
        for command in [click, .drag(x1: 20, y1: 30, x2: 100, y2: 80)] {
            let out = executor.execute(command, mapping: map, directPixels: true)
            #expect(out.ok && out.via == "pid-events")
            #expect(out.observed == ["pid": String(bound.pid)])
            #expect(poster.log.allSatisfy { $0.1 == .process(bound.pid) })
            #expect(poster.log.contains { $0.0.kind == .mouseDown })
            #expect(poster.log.contains { $0.0.kind == .mouseUp })
            poster.clear()
        }
        executor.targetAlive = { _ in false }
        #expect(executor.execute(click, mapping: map, directPixels: true).error == "stale_target")
        executor.boundTarget = { nil }
        #expect(executor.execute(click, mapping: map, directPixels: true).error == "stale_target")
        #expect(poster.log.isEmpty)
    }

    @MainActor @Test func canvasDragChecksBothEndsOnTheExecutionQueue() async {
        for (change, allowed) in [([2, 2, 14, 14], false), ([77, 77, 10, 10], false),
                                  ([65, 5, 10, 10], true), ([], true)] {
            let s = seed()
            let map = Mapping(shotW: 100, shotH: 100, display: PointerDispatchTests.display)
            s.latest = map
            s.frames[1] = map
            s.history.record(seq: 1, ts: s.clock.now(), changedRect: nil)
            var result: ExecOutcome?
            s.events.commandDone = { _, out in result = out }
            let gate = DispatchSemaphore(value: 0)
            s.work.async { gate.wait() }
            s.handle(Envelope(type: EventType.commands, ts: 1, data: [
                "cmds": [["cmd_id": "drag", "line": "drag 10 10 80 80", "frame_seq": 1, "mode": "drive"]]
            ]))
            s.history.record(seq: 2, ts: s.clock.now(), changedRect: change)
            gate.signal()
            await PointerDispatchTests().waitUntil { result != nil }
            #expect(result?.ok == allowed)
            if allowed {
                #expect(result?.planned.contains { $0.kind == .mouseDown } == true)
            } else {
                #expect(result?.error == "stale_target")
                #expect(PointerDispatchTests().recorded(s).isEmpty)
            }
        }
    }
}

extension PlanningTakeoverTests {
    @MainActor @Test(arguments: InputMode.allCases)
    func seedFrameTablesFollowSafetyAndDelegation(mode: InputMode) async throws {
        var config = SessionConfig()
        config.mode = mode
        config.recordInputOnly = true
        config.captureEnabled = false
        config.targetApp = "2147483647" // No such macOS PID, so no real AX windows.
        let s = ClientSession(config: config)
        let connection = s.connection
        let session = URLSession(configuration: .ephemeral)
        defer { session.invalidateAndCancel() }
        // Exercise sendFrame without resuming a socket.
        let socket = session.webSocketTask(with: connection.url)
        connection.task = socket
        connection.urlSession(session, webSocketTask: socket, didOpenWithProtocol: nil)
        connection.task = nil
        connection.mediaTap = { _ in }
        try #require(connection.isOpen && socket.state == .suspended)
        var sent = [AXElements]()
        connection.sentTap = { event in
            if event.type == EventType.axElements, let table = try? event.payload(AXElements.self) {
                sent.append(table)
            }
        }
        func frame(_ seq: UInt32) {
            s.sendFrame(CapturedFrame(jpeg: Data(), seq: seq, ts: s.clock.now(), width: 100, height: 100,
                                      display: PointerDispatchTests.display))
        }
        @MainActor func drain() async {
            let deadline = Date().addingTimeInterval(2)
            while s.readingElements && Date() < deadline {
                try? await Task.sleep(nanoseconds: 5_000_000)
            }
            #expect(!s.readingElements)
        }
        frame(1)
        await drain()
        let first = try #require(sent.first)
        // Frame 2’s completion cannot reach the main queue until after Seed starts.
        frame(2)
        frame(3)
        s.startLive(provider: LiveProviders.seedRealtime)
        s.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": .string(LiveProviders.seedRealtime)]))
        await drain()
        frame(4)
        await drain()
        frame(5)
        await drain()
        #expect(connection.sentFrames == 5)
        if mode == .drive || mode == .background {
            #expect(sent.map(\.frame_seq) == [1, 2, 3, 4, 5])
            return
        }
        #expect(s.elementReads.count == 2)
        #expect(sent.map(\.frame_seq) == [1])
        s.handle(Envelope(type: EventType.taskUpdated, ts: 1, data: ["task_id": 7, "state": "active"]))
        frame(6)
        await drain()
        #expect(sent.map(\.frame_seq) == [1, 6])
        #expect(sent.last?.table != first.table && sent.last?.elements != nil)
        s.handle(Envelope(type: EventType.taskUpdated, ts: 2, data: ["task_id": 7, "state": "done"]))
        frame(7)
        await drain()
        #expect(s.elementReads.count == 3)
        s.stopLive()
        frame(8)
        await drain()
        #expect(sent.map(\.frame_seq) == [1, 6, 8])
        #expect(sent.last?.elements != nil)
    }
}

extension PlanningTakeoverTests {
    @MainActor @Test(arguments: InputMode.allCases)
    func hostedVoiceDoesNotOwnPlannerQueue(mode: InputMode) async {
        var config = SessionConfig()
        config.mode = mode
        config.recordInputOnly = true
        config.captureEnabled = false
        let s = ClientSession(config: config)
        s.startLive(provider: LiveProviders.raixisRealtime)
        s.handle(Envelope(type: EventType.liveState, ts: 0, data: [
            "on": true, "provider": .string(LiveProviders.raixisRealtime)
        ]))
        s.handle(Envelope(type: EventType.liveActivity, ts: 1, data: ["who": "agent", "active": true]))
        s.handle(Envelope(type: EventType.commands, ts: 2, data: [
            "cmds": [["cmd_id": "planner", "line": "wait 300", "mode": .string(mode.rawValue)]]
        ]))
        #expect(s.inputUnfinished)
        s.handle(Envelope(type: EventType.liveActivity, ts: 3, data: [
            "who": "agent", "active": false, "interrupted": true, "cancel_actions": false
        ]))
        #expect(s.inputUnfinished)
        s.stopLive()
        #expect(s.inputUnfinished)
        s.userStop()
        #expect(!s.inputUnfinished)
    }
}
