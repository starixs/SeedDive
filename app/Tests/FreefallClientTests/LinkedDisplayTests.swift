import AppKit
import CryptoKit
import CoreVideo
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite struct LinkedDisplayTests {
    static func panel(_ id: UInt32, parent: UInt32? = nil, x: CGFloat = 0, rotation: Double = 0) -> ScreenEndpoint {
        ScreenEndpoint(id: id, parent: parent, active: parent == nil, rect: CGRect(x: x, y: 0, width: 800, height: 500),
                       scale: 1, rotation: rotation)
    }

    static let layout = DisplayTopology([panel(7), panel(3, x: -800), panel(4, parent: 3), panel(12, x: 800),
                                         panel(14, x: 1600)], main: 7)!
    static let selection = LinkedDisplays(layout: layout, foreground: 7, references: [4, 3, 12])!

    static func frame(_ id: UInt32, size: Int = 24_000, t: Double = 0) -> CapturedFrame {
        CapturedFrame(jpeg: Data(repeating: 0x42, count: size), seq: 1, ts: t, width: 800, height: 500,
                      display: layout.members[id]!.geometry, changedRect: [], captured: t)
    }

    @Test func mirrorsAreNeverExtraGrants() {
        let shared = Self.selection
        #expect(shared.sources == [7, 3, 12])
        #expect(shared.grants().issue(4) == nil)
        #expect(shared.grants().issue(14) == nil)
        #expect(LinkedDisplays(layout: Self.layout, foreground: 4, references: [3]) == nil)
        #expect(LinkedDisplays(layout: Self.layout, foreground: 4, references: [98]) == nil)
        #expect(LinkedDisplays(layout: Self.layout, foreground: 4, references: [7, 12])?.sources == [3, 7, 12])
        #expect(shared.mentioned(in: "请比较左屏和右屏的内容") == [3, 12])
        #expect(shared.mentioned(in: "第二块屏幕有几行") == [3])
        #expect(shared.mentioned(in: "read display 12") == [12])
        #expect(shared.mentioned(in: "显示器 14") == [])
        #expect(shared.mentioned(in: "显示器 123") == [])
        #expect(shared.mentioned(in: "第1屏，第三屏") == [7, 12])
        #expect(shared.mentioned(in: "read screen 2 and the input screen") == [7, 3])
        #expect(shared.mentioned(in: "11号屏，屏幕21") == [])
        #expect(shared.mentioned(in: "请查看二号屏幕") == [3])
        #expect(shared.mentioned(in: "请查看两号屏幕") == [3])
        #expect(shared.mentioned(in: "请查看第２块屏幕") == [3])
        #expect(shared.mentioned(in: "左侧的那台显示器和右边屏幕") == [3, 12])
        #expect(shared.mentioned(in: "请看一下屏幕右上角") == [])
        #expect(shared.mentioned(in: "turn down the bright screen") == [])
        #expect(shared.mentioned(in: "read the RIGHT monitor") == [12])
    }

    @Test func freshGrantRequiredForTheSamePixelsAfterRotationOrNewMirror() {
        var grants = Self.selection.grants()
        let old = grants.issue(3)!
        let current = grants.issue(7)!
        let rotated = DisplayTopology([Self.panel(7), Self.panel(3, x: -800), Self.panel(4, parent: 3, rotation: 180)], main: 7)
        grants.update(rotated, grants: [7: "foreground", 3: "reference"])
        #expect(!grants.admits(old))
        #expect(grants.admits(current))
        grants.update(nil, grants: [:])
        #expect(!grants.admits(current))
    }

    @Test func sameGeometryAfterAnUnplugCannotRestoreAPriorSelection() {
        let first = DisplayTopology([Self.panel(7), Self.panel(3, x: -800)], main: 7, generation: 10)
        let second = DisplayTopology([Self.panel(7), Self.panel(3, x: -800)], main: 7, generation: 12)
        var grants = CaptureEpochs()
        grants.update(first, grants: [7: "input", 3: "reader"])
        let read = grants.issue(3)!
        grants.update(second, grants: [7: "input", 3: "reader"])
        #expect(!grants.admits(read))
    }

    @Test func onlyUnchangedForegroundHeartbeatsRefreshSlowRequests() throws {
        var config = SessionConfig()
        config.linkedDisplays = Self.selection
        config.sharedDisplayID = 7
        config.ownerToken = BrainLaunch.newOwnerToken()
        let s = ClientSession(config: config)
        let stream = DisplayStream(Self.selection)
        let lease = stream.grants.issue(7)!
        func add(_ t: Double, size: Int = 500, send: Bool = true) throws {
            #expect(stream.enqueue(Self.frame(7, size: size, t: t), lease: lease, at: t))
            if send {
                let next = try #require(stream.next(at: t)?.foreground)
                s.recordFrame(next)
            }
        }
        try add(0)
        try add(1)
        try add(2)
        #expect(s.verifiedTime(1) == 2)
        s.brainVerified = true
        s.startLive(provider: LiveProviders.seedRealtime)
        s.handle(Envelope(type: EventType.liveState, ts: 1, data: ["on": true, "provider": .string(LiveProviders.seedRealtime)]))
        #expect(s.verifiedTime(1) == 0)
        s.stopLive()
        #expect(s.verifiedTime(1) == 2)
        try add(3, size: 505, send: false)
        try add(3.1)
        #expect(s.verifiedTime(1) == 0 && s.verifiedTime(5) == 3.1)
        #expect(s.verifiedTime(4) == nil)
        s.close()
    }

    @Test func clutteredLinesCanOnlyTriggerOneBoundedLocalRetry() {
        let clutter = ScreenTextEvidence.Span(text: "?", confidence: 0.3, box: [0.2, 0.7, 0.5, 0.08])
        let row = ScreenTextEvidence.Span(text: "ABC", confidence: 0.3, box: [0.1, 0.4, 0.2, 0.06])
        let ok = ScreenTextEvidence.Span(text: "ABC", confidence: 1, box: [0, 0, 1, 1])
        let rect = ScreenTextEvidence.retryRegion([clutter, row, clutter, clutter])
        #expect(rect?.contains(CGPoint(x: 0.2, y: 0.57)) == true)
        #expect(rect?.contains(CGPoint(x: 0.2, y: 0.25)) == false)
        #expect(ScreenTextEvidence.retryRegion([ok, clutter]) == nil)
        #expect(ScreenTextEvidence.retryRegion([]) == nil)
    }

    @Test func isolatedTitleIsPreferredToAHighContrastGrid() {
        typealias Line = ScreenTextEvidence.Span
        let title = Line(text: "预算明细", confidence: 0.5, box: [0.13, 0.44, 0.22, 0.085])
        let decoration = [0.92, 0.80, 0.67].map { Line(text: "?", confidence: 0.3, box: [0.14, $0, 0.5, 0.09]) }
        let region = ScreenTextEvidence.retryRegion(decoration + [title])
        #expect(region?.contains(CGPoint(x: 0.24, y: 0.52)) == true)
        #expect(ScreenTextEvidence.confirmed([title], against: decoration).isEmpty)
        let other = Line(text: "预算总表", confidence: 0.5, box: title.box)
        #expect(ScreenTextEvidence.confirmed([other], against: [title]).isEmpty)
        let differentRow = Line(text: title.text, confidence: 0.5, box: [0.1, 0.2, 0.2, 0.06])
        #expect(ScreenTextEvidence.confirmed([differentRow], against: [title]).isEmpty)
        #expect(ScreenTextEvidence.confirmed([title], against: [title]).first?.repeatedInCrop == true)
        let local = CGRect(x: 0.25, y: 0.125, width: 0.5, height: 0.25)
        let crop = CGRect(x: 0.125, y: 0.5, width: 0.5, height: 0.25)
        #expect(ScreenTextEvidence.normalizedBox(local, in: crop) == [0.25, 0.40625, 0.25, 0.0625])
    }

    @Test func foregroundPreemptsThumbnailsWithoutMixingPacketsOrHistory() throws {
        let stream = DisplayStream(Self.selection, bitsPerSecond: 500_000)
        let g = stream.grants
        let front = g.issue(7)!
        let side = g.issue(3)!
        var compressed = Self.frame(12)
        compressed.preview = (Data(repeating: 8, count: 400), 400, 250)
        #expect(stream.enqueue(Self.frame(3), lease: side, at: 0))
        let first = try #require(stream.next(at: 0))
        #expect(first.media.seq == 1 && first.media.payload.count == 8192 + 49)
        #expect(first.foreground == nil)
        #expect(stream.enqueue(Self.frame(7), lease: front, at: 0.001))
        #expect(stream.enqueue(compressed, lease: g.issue(12)!, at: 0.001))
        var seqs: [UInt32] = []
        var published: [UInt32] = []
        var bodies = [UInt32: Data]()
        var digests = [UInt32: Data]()
        var output: DisplayStream.Output? = first
        while let part = output {
            let frame = try MediaFrame.decode(part.media.encoded())
            #expect(frame.kind == .displaySegment)
            let payload = frame.payload
            let offset = payload[4..<8].reduce(0) { $0 * 256 + Int($1) }
            #expect(bodies[frame.seq, default: Data()].count == offset)
            #expect(payload[13..<17].reduce(0) { $0 * 256 + Int($1) } == 1)
            if offset == 0 { digests[frame.seq] = payload[17..<49] }
            bodies[frame.seq, default: Data()].append(payload.dropFirst(offset == 0 ? 49 : 17))
            if let active = part.foreground { published.append(active.seq) }
            seqs.append(frame.seq)
            output = stream.next(at: 0.01)
        }
        #expect(seqs == [1, 2, 2, 2, 1, 1, 3])
        #expect(published == [2] && stream.pending == 0)
        for (seq, body) in bodies {
            #expect(digests[seq] == Data(SHA256.hash(data: body)))
            let n = body.prefix(2).reduce(0) { $0 * 256 + Int($1) }
            let meta = try JSONDecoder().decode(FrameMeta.self, from: body[2..<(2+n)])
            #expect(meta.seq == seq)
            #expect(meta.width == (seq == 3 ? 400 : 800))
        }
    }

    @Test func markedScreenRetainsFullDetailEvenUnderPressure() throws {
        let stream = DisplayStream(Self.selection, bitsPerSecond: 100_000)
        stream.prioritize([12], at: 0)
        var sample = Self.frame(12)
        sample.preview = (Data([1, 2]), 1, 1)
        #expect(stream.enqueue(sample, lease: stream.grants.issue(12)!, at: 0))
        let head = try #require(stream.next(at: 0))
        #expect(head.media.payload[12] == 3 && head.media.payload.count == 8192 + 49)
        let stale = stream.grants.issue(12)!
        stream.reset(at: 0.2)
        #expect(stream.pending == 0 && stream.next(at: 0.3) == nil)
        #expect(!stream.enqueue(Self.frame(12, t: 0.4), lease: stale, at: 0.4))
        #expect(!stream.enqueue(sample, lease: stream.grants.issue(12)!, at: 0.4))
        #expect(stream.enqueue(Self.frame(12, t: 0.5), lease: stream.grants.issue(12)!, at: 0.5))
        #expect(stream.next(at: 2.0) == nil)
        stream.reset(at: 2, stop: true)
        #expect(!stream.enqueue(Self.frame(12, t: 3), lease: stale, at: 3))
    }

    @Test func latestForegroundAndBackgroundOnlyUnderBackpressure() throws {
        let stream = DisplayStream(Self.selection)
        for i in 0..<150 {
            let id: UInt32 = i.isMultiple(of: 2) ? 7 : 3
            let t = Double(i) / 1000
            #expect(stream.enqueue(Self.frame(id, size: 500, t: t), lease: stream.grants.issue(id)!, at: t))
            #expect(stream.pending <= 2)
        }
        let active = try #require(stream.next(at: 0.2))
        #expect(active.foreground?.seq == 149)
        #expect(stream.next(at: 0.2)?.media.seq == 150)
        #expect(stream.next(at: 0.2) == nil)
    }

    @Test func firstForegroundAfterTheRequestIsNotCoalescedAway() {
        let stream = DisplayStream(Self.selection)
        let lease = stream.grants.issue(7)!
        stream.prioritize([3], at: 0)
        for index in 0..<6 {
            let t = Double(index) / 10
            #expect(stream.enqueue(Self.frame(7, size: 600, t: t), lease: lease, at: t))
        }
        #expect(stream.pending == 2)
        #expect(stream.next(at: 0.7)?.foreground?.seq == 1)
        #expect(stream.next(at: 0.8)?.foreground?.seq == 6)
    }

    @MainActor @Test func streamsAreNeverInferredFromTheDeviceList() throws {
        var cfg = SessionConfig()
        cfg.sharedDisplayID = 7
        cfg.ownerToken = BrainLaunch.newOwnerToken()
        #expect(!ClientSession(config: cfg).capabilities.contains("live.shared-displays"))
        cfg.linkedDisplays = Self.selection
        let s = ClientSession(config: cfg)
        s.inventory = { Self.layout }
        var messages: [Envelope] = []
        s.connection.sentTap = { messages.append($0) }
        s.opened()
        let envelope = try #require(messages.first)
        let create = try envelope.payload(SessionCreate.self)
        #expect(create.displays.map(\.id) == [7, 3, 12])
        #expect(create.capabilities?.contains("screen.segments.v1") == true)
        var failure = ""
        s.events.sharingEnded = { failure = $0 }
        var hello = SessionCreated(session: "no-support")
        hello.owner_proof = s.expectedBrainProof
        #expect(!s.created(hello))
        #expect(failure == "display_handshake" && s.stopped && s.linkedCapture == nil)
        cfg.ownerToken = nil
        #expect(ClientSession(config: cfg).linkedSelection == nil)
        cfg.ownerToken = BrainLaunch.newOwnerToken()
        cfg.captureEnabled = false
        #expect(ClientSession(config: cfg).linkedSelection == nil)
        cfg.captureEnabled = true
        cfg.captureMode = .app
        cfg.targetApp = "Private"
        #expect(ClientSession(config: cfg).linkedSelection == nil)
    }

    @MainActor @Test func privacyHoldStopAndLayoutChangeDiscardInflightCallbacks() async throws {
        let group = LinkedDisplayCapture(Self.selection, options: CaptureOptions(), clock: SessionClock())
        var topology: DisplayTopology? = Self.layout
        group.inventory = { topology }
        var callbacks = [(Bool) -> Void]()
        var published = [UInt32]()
        var ended = 0
        var holds = [Bool]()
        group.foreground = { published.append($0.seq) }
        group.onHold = { why, _ in holds.append(why != nil) }
        group.onFailure = { _ in ended += 1 }
        group.write = { _, completion in callbacks.append(completion) }
        group.receive(Self.frame(14, size: 10), from: 14)
        group.receive(Self.frame(3, size: 10), from: 7)
        #expect(callbacks.isEmpty)
        group.receive(Self.frame(7, size: 10), from: 7)
        #expect(callbacks.count == 1)
        group.maskChanged(3, why: .noAccess, since: 0)
        group.maskChanged(12, why: .noAccess, since: 0)
        group.maskChanged(3, why: nil, since: 0)
        callbacks.removeFirst()(true)
        await Task.yield()
        #expect(published.isEmpty && holds == [true])
        group.maskChanged(12, why: nil, since: 0)
        #expect(holds == [true, false])
        group.receive(Self.frame(7, size: 10, t: group.timestamp()), from: 7)
        for _ in 0..<20 where callbacks.isEmpty { try await Task.sleep(for: .milliseconds(10)) }
        let finish = try #require(callbacks.first)
        topology = nil
        finish(true)
        for _ in 0..<20 where ended == 0 { try await Task.sleep(for: .milliseconds(10)) }
        #expect(ended == 1 && group.stream.stopped && published.isEmpty)
        group.stop()
        #expect(!group.checkLayout() && ended == 1)
    }

    @MainActor @Test func recoveringAnAnswerPrioritizesFreshReferencesButNeverRestoresAnOldGrant() throws {
        let group = LinkedDisplayCapture(Self.selection, options: CaptureOptions(), clock: SessionClock())
        defer { group.stop() }
        var now = 1.0
        group.timestamp = { now }
        group.beginQuestion("对比第一屏与第二屏")
        let old = try #require(group.stream.grants.issue(12))
        group.maskChanged(3, why: .focusedUnknown, since: now)
        now = 2
        group.maskChanged(3, why: nil, since: 1)
        #expect(!group.stream.grants.admits(old))
        var f = Self.frame(12, size: 1024, t: 2.1)
        f.preview = (Data([1]), 1, 1)
        #expect(group.stream.enqueue(f, lease: group.stream.grants.issue(12)!, at: 2.2))
        #expect(group.stream.next(at: 2.2)?.media.payload[12] == 3)
        group.endQuestion()
        group.maskChanged(3, why: .focusedUnknown, since: now)
        group.maskChanged(3, why: nil, since: now)
        f.seq = 2
        #expect(group.stream.enqueue(f, lease: group.stream.grants.issue(12)!, at: 2.2))
        #expect(group.stream.next(at: 2.2)?.media.payload[12] == 4)
    }

    @Test func inputStartsFirstAndReferenceWatchdogsUseDifferentPhases() {
        for count in [2, 3, 8, 64] {
            for heartbeat in [0.5, 0.75, 1, 4] {
                let phases = (0..<count).map {
                    LinkedDisplayCapture.captureOffset(index: $0, count: count, heartbeat: heartbeat)
                }
                #expect(phases.first == 0)
                #expect(Set(phases).count == count)
                #expect(phases == phases.sorted())
                #expect(phases.last! < min(0.5, heartbeat / 2))
            }
        }
        #expect(LinkedDisplayCapture.captureOffset(index: 0, count: 1, heartbeat: .infinity) == 0)
    }

    @Test func concurrentCapturesEachRequireTheirOwnPasswordVerdict() async {
        let prober = Prober()
        await withTaskGroup(of: Bool.self) { calls in
            for i in 1...16 {
                calls.addTask {
                    let bounds = CGRect(x: i * 50, y: 0, width: 21, height: 20)
                    let result = prober.run(limit: 2) { .secure(bounds) }
                    return result == .secure(bounds)
                }
            }
            for await matched in calls { #expect(matched) }
        }
        // An expired caller cannot take an empty slot and start new AX work.
        #expect(prober.run(limit: 0) { Issue.record("Expired probe ran"); return .none } == .unknown)
    }

    @Test func keysNeedAnIdentifiedFieldWhollyInsideTheInputDisplay() {
        let executor = Executor(mode: .drive)
        executor.linkedDisplay = Self.selection.geometries.first
        executor.focusedBounds = { _ in CGRect(x: 10, y: 10, width: 120, height: 40) }
        #expect(executor.acceptsLinkedKey(19))
        #expect(!executor.acceptsLinkedKey(nil))
        #expect(!executor.acceptsLinkedKey(getpid()))
        for rect: CGRect? in [nil, .zero, CGRect(x: -20, y: 10, width: 120, height: 40),
                              CGRect(x: 850, y: 20, width: 120, height: 40)] {
            executor.focusedBounds = { _ in rect }
            #expect(!executor.acceptsLinkedKey(19))
        }
    }

    @Test func afterClickMustStillBeOnTheInputDisplayEvenInTheSameProcess() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .background, targetApp: "Canvas", poster: poster)
        let target = ProcessIdentity(pid: 2147483647, startSec: 1, startUsec: 0)
        let display = Self.selection.geometries[0]
        let map = Mapping(shotW: 800, shotH: 500, display: display)
        ex.linkedDisplay = display
        ex.boundTarget = { target }
        ex.targetAlive = { $0 == target }
        let initial = CGRect(x: 20, y: 40, width: 30, height: 20)
        var field = initial
        var writes = 0
        ex.focusedBounds = { _ in field }
        ex.pixelHit = { pid, _ in
            Executor.PixelHit(pid: pid, frame: field, enabled: true, insert: { _, _ in
                writes += 1
                return ExecOutcome(ok: true, via: "ax-insert")
            }, press: nil)
        }
        let click = Command.click(x: 30, y: 45, button: .left, count: 1)
        for move in [true, false] {
            let ack = ex.execute(click, mapping: map, directPixels: true, commandID: "c_1")
            #expect(ack.ok && ack.observed["text_target"] == "bound")
            let count = poster.log.count
            if move { field.origin.x += 800 }
            let out = ex.execute(.type(text: "test"), mapping: nil, afterClick: "c_1")
            #expect(move ? out.error == "focus_unverified" : out.ok)
            field = initial
            #expect(!ex.execute(.type(text: "test"), mapping: nil, afterClick: "c_1").ok)
            #expect(writes == (move ? 0 : 1) && poster.log.count == count)
        }
    }

    @MainActor @Test func fastInputCannotBeatAmbiguityAndAnExplicitNewRequestCanResume() async throws {
        var cfg = SessionConfig()
        cfg.captureMode = .screen
        cfg.mode = .drive
        cfg.recordInputOnly = true
        cfg.sharedDisplayID = 7
        cfg.linkedDisplays = Self.selection
        cfg.ownerToken = BrainLaunch.newOwnerToken()
        let s = ClientSession(config: cfg)
        s.brainVerified = true
        s.inventory = { Self.layout }
        s.beginLinkedCapture = { _ in }
        s.startLinkedCapture(Self.selection)
        defer { s.close() }
        let group = try #require(s.linkedCapture)
        group.timestamp = { 0 }
        group.write = { _, done in done(true) }
        group.recognize = { frame, lease, _ in
            let digest = SHA256.hash(data: frame.jpeg).map { String(format: "%02x", $0) }.joined()
            let span = ScreenTextEvidence.Span(text: "报价单", confidence: 1, box: [0, 0, 0.3, 0.2])
            return ScreenTextEvidence(source: lease.source, epoch: lease.epoch, issuance: lease.issuance,
                                      sequence: frame.seq, digest: digest, spans: [span], revision: 1)
        }
        for source in Self.selection.sources {
            group.receive(Self.frame(source, size: 400, t: group.timestamp()), from: source)
        }
        for _ in 0..<50 where s.lastFrameSeq == 0 { try await Task.sleep(for: .milliseconds(10)) }
        try #require(s.lastFrameSeq == 1)
        var replies = [ExecOutcome]()
        s.events.commandDone = { _, out in replies.append(out) }
        func ask(_ id: String, _ text: String) throws {
            let task = TaskUpdated(taskID: id, state: "active", title: text, origin: "user")
            s.handle(Envelope(type: EventType.taskUpdated, ts: s.clock.now(), data: try JSONValue.from(task)))
            let command = WireCommand(cmdID: id, line: "click 10 20", frameSeq: s.lastFrameSeq, mode: "drive")
            let payload = try JSONValue.from(CommandsEvent(cmds: [command]))
            s.handle(Envelope(type: EventType.commands, ts: s.clock.now(), data: payload))
        }
        try ask("a", "请打开报价单")
        #expect(s.inputUnfinished && replies.isEmpty)
        for _ in 0..<100 where replies.isEmpty { try await Task.sleep(for: .milliseconds(10)) }
        let rejected = try #require(replies.first)
        #expect(!rejected.ok && rejected.via == "none" && rejected.planned.isEmpty)
        #expect(rejected.error == "read_only_display")
        // A fresh request gets its own current foreground, even on a busy CI machine.
        var fresh = Self.frame(7, size: 400, t: s.clock.now())
        fresh.seq = 4
        s.recordFrame(fresh)
        try ask("b", "请在第1屏打开报价单")
        for _ in 0..<100 where replies.count == 1 { try await Task.sleep(for: .milliseconds(10)) }
        #expect(replies.count == 2 && replies.last?.ok == true)
        try ask("c", "请打开报价单")
        s.userStop()
        for _ in 0..<100 where group.isRecognizing { try await Task.sleep(for: .milliseconds(10)) }
        #expect(replies.count == 2 && !s.inputUnfinished && s.stopped)
    }

    @MainActor @Test func unanchoredAnswerIsShownWhileReferenceInputIsBlocked() throws {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.recordInputOnly = true
        cfg.sharedDisplayID = 7
        cfg.linkedDisplays = Self.selection
        cfg.ownerToken = BrainLaunch.newOwnerToken()
        let s = ClientSession(config: cfg)
        s.brainVerified = true
        s.inventory = { Self.layout }
        s.beginLinkedCapture = { _ in }
        s.startLinkedCapture(Self.selection)
        defer { s.close() }
        s.recordFrame(Self.frame(7, t: s.clock.now()))
        s.linkedCapture?.prioritize("请读第二屏的标题")
        try #require(s.linkedCapture?.needsScreenChoice == true)
        var replies = [ExecOutcome]()
        s.events.commandDone = { _, out in replies.append(out) }
        let lines = ["answer \"Title\"", "answer 0 0 \"Here\"", "point 0 0", "click 0 0"]
        for (index, line) in lines.enumerated() {
            let command = WireCommand(cmdID: String(index), line: line, frameSeq: 1, mode: "drive")
            let payload = try JSONValue.from(CommandsEvent(cmds: [command]))
            s.handle(Envelope(type: EventType.commands, ts: s.clock.now(), data: payload))
            let result = try #require(replies.last)
            #expect(result.ok == (index == 0))
            if index != 0 { #expect(result.error == "read_only_display") }
        }
        #expect(replies.count == 4)
    }

    @Test func fullAndPreviewUseTheSameRedaction() throws {
        var opt = CaptureOptions()
        opt.mode = .screen
        opt.makePreview = true
        var frames = [CapturedFrame]()
        let capturer = ScreenCapturer(options: opt, clock: SessionClock()) { frames.append($0) }
        let display = Self.selection.geometries[1]
        capturer.secureFields = { _ in .mask([CGRect(x: -500, y: 150, width: 200, height: 200)]) }
        var buffer: CVPixelBuffer?
        CVPixelBufferCreate(nil, 800, 500, kCVPixelFormatType_32BGRA, nil, &buffer)
        let pb = try #require(buffer)
        CVPixelBufferLockBaseAddress(pb, [])
        memset(CVPixelBufferGetBaseAddress(pb), 255, CVPixelBufferGetBytesPerRow(pb) * 500)
        CVPixelBufferUnlockBaseAddress(pb, [])
        capturer.emit(pb, width: 800, height: 500, changed: [], area: display)
        let full = try #require(frames.first)
        let small = try #require(full.preview)
        #expect(small.width == 480 && small.height == 300)
        for (bytes, width, height) in [(full.jpeg, 800, 500), (small.jpeg, 480, 300)] {
            let luma = MaskTests.luma(bytes)
            #expect(luma.px[(height / 2) * width + width / 2] < 10)
            #expect(luma.px[width * 10 + 10] > 240)
        }
        capturer.secureFields = { _ in .hold(.noAccess) }
        capturer.emit(pb, width: 800, height: 500, changed: [], area: display)
        #expect(frames.count == 1)
    }

    @MainActor @Test func identicalHeartbeatKeepsAReadingButAnotherImageOrRegrantDoesNot() async throws {
        for scenario in ["heartbeat", "change", "reset", "duplicate", "correction"] {
            let group = LinkedDisplayCapture(Self.selection, options: CaptureOptions(), clock: SessionClock())
            group.timestamp = { 0 }
            group.inventory = { Self.layout }
            group.write = { _, done in done(true) }
            var matches = [[UInt32]]()
            group.onMatches = { matches.append($0) }
            let entered = DispatchSemaphore(value: 0)
            let resume = DispatchSemaphore(value: 0)
            group.recognize = { frame, lease, _ in
                if frame.seq == 1 && frame.display.id == 3 {
                    entered.signal()
                    _ = resume.wait(timeout: .now() + 3)
                }
                let digest = SHA256.hash(data: frame.jpeg).map { String(format: "%02x", $0) }.joined()
                let span = ScreenTextEvidence.Span(text: "报价单", confidence: 0.97, box: [0, 0, 0.2, 0.1])
                return ScreenTextEvidence(source: lease.source, epoch: lease.epoch, issuance: lease.issuance,
                                          sequence: frame.seq, digest: digest, spans: frame.jpeg.first == 0x42 ? [span] : [], revision: 1)
            }
            var sample = Self.frame(3, size: 500, t: group.timestamp())
            group.receive(sample, from: 3)
            for id: UInt32 in [7, 12] {
                var other = Self.frame(id, size: 500, t: group.timestamp())
                if scenario != "duplicate" || id == 7 { other.jpeg[0] = 0x41 }
                group.receive(other, from: id)
            }
            group.prioritize("帮我看报价单")
            let ready = await withCheckedContinuation { continuation in
                DispatchQueue.global().async {
                    continuation.resume(returning: entered.wait(timeout: .now() + 2) == .success)
                }
            }
            try #require(ready)
            sample.ts = group.timestamp()
            sample.seq += 1
            if scenario == "change" { sample.jpeg[0] = 0x41 }
            if scenario == "reset" { group.reset() }
            if scenario == "correction" { group.prioritize("我说的是第三屏") }
            group.receive(sample, from: 3)
            resume.signal()
            for _ in 0..<100 where group.isRecognizing { try await Task.sleep(for: .milliseconds(10)) }
            #expect(!group.isRecognizing)
            switch scenario {
            case "heartbeat": #expect(matches == [[3]])
            case "duplicate": #expect(matches == [[3, 12]])
            case "correction": #expect(matches == [[12]])
            default: #expect(matches.isEmpty)
            }
            group.stop()
        }
    }

    @MainActor @Test func aSlowSecondScreenCanStillMakeTheFirstMatchAmbiguous() async throws {
        let group = LinkedDisplayCapture(Self.selection, options: CaptureOptions(), clock: SessionClock())
        group.timestamp = { 0 }
        group.inventory = { Self.layout }
        group.write = { _, done in done(true) }
        var matches = [[UInt32]]()
        group.onMatches = { matches.append($0) }
        group.recognize = { frame, lease, _ in
            let hash = SHA256.hash(data: frame.jpeg).map { String(format: "%02x", $0) }.joined()
            let label = ScreenTextEvidence.Span(text: "草稿", confidence: 1, box: [0, 0, 0.1, 0.2])
            return ScreenTextEvidence(source: lease.source, epoch: lease.epoch, issuance: lease.issuance,
                                      sequence: frame.seq, digest: hash, spans: [label], revision: 1)
        }
        group.receive(Self.frame(7, size: 300, t: group.timestamp()), from: 7)
        group.prioritize("打开草稿")
        try await Task.sleep(for: .milliseconds(20))
        #expect(matches.isEmpty && group.awaitingTarget)
        for id: UInt32 in [3, 12] { group.receive(Self.frame(id, size: 300, t: group.timestamp()), from: id) }
        for _ in 0..<100 where group.awaitingTarget { try await Task.sleep(for: .milliseconds(10)) }
        #expect(group.needsScreenChoice && matches == [[7, 3, 12]])
        group.stop()
    }

    @MainActor @Test func recheckEarlierScreensThatChangeWhileTheLastOneIsBeingRead() async throws {
        let group = LinkedDisplayCapture(Self.selection, options: CaptureOptions(), clock: SessionClock())
        group.timestamp = { 0 }
        group.inventory = { Self.layout }
        group.write = { _, done in done(true) }
        var matches = [[UInt32]]()
        group.onMatches = { matches.append($0) }
        group.recognize = { [weak group] frame, lease, _ in
            if lease.source == 12 {
                DispatchQueue.main.async {
                    guard let group else { return }
                    var newer = Self.frame(3, size: 401, t: group.timestamp())
                    newer.seq = 2
                    group.receive(newer, from: 3)
                }
            }
            let hash = SHA256.hash(data: frame.jpeg).map { String(format: "%02x", $0) }.joined()
            let label = ScreenTextEvidence.Span(text: "草稿", confidence: 1, box: [0, 0, 0.1, 0.2])
            let present = lease.source == 7 || (lease.source == 3 && frame.seq == 2)
            return ScreenTextEvidence(source: lease.source, epoch: lease.epoch, issuance: lease.issuance,
                                      sequence: frame.seq, digest: hash, spans: present ? [label] : [], revision: 1)
        }
        for id in Self.selection.sources { group.receive(Self.frame(id, size: 300, t: group.timestamp()), from: id) }
        group.prioritize("打开草稿")
        for _ in 0..<200 where group.awaitingTarget { try await Task.sleep(for: .milliseconds(10)) }
        #expect(group.needsScreenChoice && matches == [[7, 3]])
        group.stop()
    }

    @MainActor @Test func theLookupDeadlineIsExactlyFourSecondsAndCannotReopenInput() {
        let group = LinkedDisplayCapture(Self.selection, options: CaptureOptions(), clock: SessionClock())
        var now = 10.0
        group.timestamp = { now }
        var answers = 0
        group.onTargetReady = { answers += 1 }
        group.prioritize("显示报价单")
        now = 13.999
        group.expireLookup()
        #expect(group.awaitingTarget && answers == 0)
        now = 14
        group.expireLookup()
        group.expireLookup()
        #expect(!group.awaitingTarget && group.needsScreenChoice && answers == 1)
        group.stop()
    }
}
