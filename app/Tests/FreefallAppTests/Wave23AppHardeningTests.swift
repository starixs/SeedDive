import CoreGraphics
import Foundation
@testable import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

private final class StubMicForWave23: MicrophoneStreaming {
    var deviceID: UInt32?
    var onChunk: ((Data) -> Void)?
    var onLevel: ((Double) -> Void)?
    var hasInputDevice = true
    var starts = 0
    var stops = 0
    func start() throws { starts += 1 }
    func stop() { stops += 1 }
}

private final class CapturePasteboardWave23: PasteboardWriting {
    var text: String?
    func write(_ text: String) -> Bool {
        self.text = text
        return true
    }
}

@Suite struct Wave23AppHardeningTests {
    // MARK: - 1. AppState audio callback concurrency (audioSeq + session + live under audioWatchLock)

    @Test @MainActor func appStateAudioCallbacksAreRaceFreeAcrossSessionAndLiveMutations() throws {
        let suite = "Wave23AppHardeningTests.audio.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let mic = StubMicForWave23()
        let state = AppState(store: store, mic: mic, edition: .openSource)
        state.provider = "OpenAI"
        state.model = "gpt-6-luna"
        state.consent = Disclosure.Consent(accepted: Set(state.recipients(includeLive: true)))
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        state.recordReadiness = { _ in }
        state.startAudioWatch = { _ in { } }

        let c1 = ClientSession(config: SessionConfig(), overlay: state.overlay)
        let c2 = ClientSession(config: SessionConfig(), overlay: state.overlay)
        let seqLock = NSLock()
        var seenSeqs: [UInt32] = []
        c1.connection.mediaTap = { frame in seqLock.withLock { seenSeqs.append(frame.seq) } }
        c2.connection.mediaTap = { frame in seqLock.withLock { seenSeqs.append(frame.seq) } }

        state.session = c1
        state.wire(c1)
        state.status = .connected
        state.startListening()
        let chunkCb = try #require(mic.onChunk)
        let levelCb = try #require(mic.onLevel)

        let group = DispatchGroup()
        // Emit PCM chunks and levels concurrently from background queues while main thread swaps session & reads audioSeq
        for _ in 0..<4 {
            group.enter()
            DispatchQueue.global(qos: .userInitiated).async {
                let pcm = Data(repeating: 7, count: 320)
                for _ in 0..<30 {
                    chunkCb(pcm)
                    levelCb(0.25)
                }
                group.leave()
            }
        }
        for i in 0..<20 {
            state.session = i.isMultiple(of: 2) ? c2 : c1
            _ = state.audioSeq
        }
        group.wait()
        state.stopListening()

        let captured = seqLock.withLock { seenSeqs }
        #expect(!captured.isEmpty)
        #expect(state.audioSeq == UInt32(captured.count))
        #expect(Set(captured).count == captured.count, "every emitted audio chunk must receive a unique monotonic audioSeq")
    }

    // MARK: - 2. AppState+Report: FileHandle.seek brain tail, ownerToken redaction, client.log, MediaStats & FinalReviewStats

    @Test @MainActor func diagnosticReportReadsTailScrubsOwnerTokenAndIncludesClientLogsAndStats() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("wave23-report-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        let suite = "Wave23AppHardeningTests.report.\(UUID().uuidString)"
        let store = UserDefaults(suiteName: suite)!
        defer { store.removePersistentDomain(forName: suite) }

        let state = AppState(store: store, edition: .openSource)
        state.keyIsSaved = { _ in true }
        state.brainKeys = { _ in ["OPENAI_API_KEY": "sk-key-hidden-123"] }
        state.provider = "OpenAI"
        state.model = "gpt-6-luna"
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
        state.brain.logURL = dir.appendingPathComponent("brain.log")
        let clientLog = ClientLogStore(logURL: dir.appendingPathComponent("client.log"), mirrorToOSLog: false)
        state.clientLogs = clientLog
        let board = CapturePasteboardWave23()
        state.pasteboard = board

        // Write a > 512 KB brain.log where the owner token leaks in the tail
        let ownerSecret = "owner_tok_9876543210_secret"
        var bigBrainLog = Data(repeating: UInt8(ascii: "x"), count: 550_000)
        bigBrainLog.append(Data("\nbrain listening on ws://127.0.0.1:8765 token=\(ownerSecret)\n".utf8))
        try bigBrainLog.write(to: state.brain.logURL)

        // Verify brainLogsForReport respects maxBytes via FileHandle.seek
        let tails = state.brainLogsForReport(maxBytes: 1024)
        #expect(tails.count == 1)
        #expect(tails[0].text.utf8.count <= 1024)
        #expect(tails[0].text.contains("brain listening on"))

        // Record a client log entry
        clientLog.log(.input, level: .warning, "user input tap disabled reason=timeout reenabled=true owner=\(ownerSecret)")
        clientLog.flush()

        // Populate session mediaStats + finalReviewStats + ownerToken
        var cfg = SessionConfig()
        cfg.ownerToken = ownerSecret
        cfg.captureEnabled = false
        cfg.inputTap = false
        let client = ClientSession(config: cfg, overlay: state.overlay)
        client.connection.maxInFlightVideo = 1
        var stalledDone: ((Error?) -> Void)?
        client.connection.mediaSender = { _, done in stalledDone = done }
        _ = client.connection.send(media: MediaFrame(kind: .jpeg, ts: 1, seq: 1, payload: Data([1])))
        _ = client.connection.send(media: MediaFrame(kind: .jpeg, ts: 2, seq: 2, payload: Data([2])))
        client.finalReviewGate.recordVeto(.gate2ReadOnlyOrTarget)
        client.finalReviewGate.recordInterrupt(at: 5.0, advanceEpoch: false)
        state.session = client

        // Also test that stats survive after session closes (`state.session = nil`)
        state.copyReport()
        let activeReport = try #require(board.text)
        #expect(activeReport.contains("Media: sentFrames=1, droppedFrames=1, sentEvents=0"))
        #expect(activeReport.contains("FinalReview: evaluated=0, allowed=0, g1=0, g2=1, g3=0, g4=0, ann=0/0, waitCredits=0, interrupts=1"))
        #expect(activeReport.contains("--- client.log:"))
        #expect(activeReport.contains("user input tap disabled reason=timeout reenabled=true"))
        #expect(!activeReport.contains(ownerSecret), "session/brain ownerToken must be scrubbed from diagnostic report")
        #expect(!activeReport.contains("sk-key-hidden-123"))

        stalledDone?(nil)
        state.session = nil
        let afterCloseReport = state.diagnosticReport()
        #expect(afterCloseReport.contains("Media: sentFrames=1, droppedFrames=1, sentEvents=0"))
        #expect(afterCloseReport.contains("FinalReview: evaluated=0, allowed=0, g1=0, g2=1, g3=0, g4=0, ann=0/0, waitCredits=0, interrupts=1"))
    }

    // MARK: - 3. GlobalShortcutTap disable telemetry

    @Test func globalShortcutTapLogsDisableReasonAndCounts() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("shortcut-tap-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        let logStore = ClientLogStore(logURL: dir.appendingPathComponent("client.log"), mirrorToOSLog: false)
        let tap = GlobalShortcutTap()
        tap.logger = logStore

        #expect(tap.handleTapDisabled(type: .tapDisabledByTimeout, reenable: { true }))
        #expect(!tap.handleTapDisabled(type: .tapDisabledByUserInput, reenable: { false }))

        #expect(tap.timeoutDisableCount == 1)
        #expect(tap.userInputDisableCount == 1)
        #expect(tap.reenableFailureCount == 1)

        let logs = logStore.readTail()
        #expect(logs.contains("global_shortcut_tap disabled reason=timeout reenabled=true"))
        #expect(logs.contains("global_shortcut_tap disabled reason=user_input reenabled=false"))
    }
}
