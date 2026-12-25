import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Push to talk always has a path that works: when the brain's speech paths
/// fail, Apple's on-device speech transcribes the app's own copy. A fake
/// recognizer stands in for Apple's; no microphone, no window, no network.
final class FakeRecognizer: OnDeviceRecognizer {
    var onDevice: Bool
    var allowed: Bool
    var result: Result<String, Error>
    var heard: [Data] = []
    var beforeResult: (() async -> Void)?

    init(onDevice: Bool = true, allowed: Bool = true, result: Result<String, Error> = .success("open safari")) {
        self.onDevice = onDevice
        self.allowed = allowed
        self.result = result
    }

    func supportsOnDevice(_ locale: Locale) -> Bool { onDevice }
    func authorize() async -> Bool { allowed }
    func transcribe(_ pcm: Data, locale: Locale) async throws -> String {
        heard.append(pcm)
        await beforeResult?()
        return try result.get()
    }
}

@MainActor @Suite struct OnDeviceSpeechTests {
    @Test func theOrderIsConfiguredThenDownloadedThenAppleThenSetUp() {
        #expect(SpeechFallback.order == [.configured, .downloadedLocal, .appleOnDevice, .setUp])
    }

    @Test func appleIsChosenOnlyWhenTheBrainAskedAndItRunsOnDevice() async {
        let en = Locale(identifier: "en-US")
        #expect(await SpeechFallback.choose(brainAsked: true, recognizer: FakeRecognizer(), locale: en, hasAudio: true)
            == .appleOnDevice)
        #expect(await SpeechFallback.choose(brainAsked: false, recognizer: FakeRecognizer(), locale: en, hasAudio: true)
            == .setUp)
        #expect(await SpeechFallback.choose(brainAsked: true, recognizer: nil, locale: en, hasAudio: true) == .setUp)
        #expect(await SpeechFallback.choose(brainAsked: true, recognizer: FakeRecognizer(), locale: en, hasAudio: false)
            == .setUp)
        #expect(await SpeechFallback.choose(brainAsked: true, recognizer: FakeRecognizer(allowed: false), locale: en,
                                            hasAudio: true) == .setUp)
    }

    @Test func aLanguageWithoutOnDeviceRecognitionNeverGoesToAServer() async {
        let r = FakeRecognizer(onDevice: false)
        #expect(await SpeechFallback.choose(brainAsked: true, recognizer: r, locale: Locale(identifier: "xx"),
                                            hasAudio: true) == .setUp)
        #expect(r.heard.isEmpty)
    }

    @Test func theRealRequestIsAlwaysOnDevice() {
        let request = AppleOnDeviceSpeech.request()
        #expect(request.requiresOnDeviceRecognition)
        #expect(!request.shouldReportPartialResults)
    }

    @Test func pushToTalkPCMBecomesA24kMonoBuffer() throws {
        let pcm = PCMChunker.littleEndian([1, -2, 300])
        let b = try #require(AppleOnDeviceSpeech.buffer(pcm))
        #expect(b.format.sampleRate == 24_000 && b.format.channelCount == 1)
        #expect(b.frameLength == 3)
        let s = try #require(b.int16ChannelData?[0])
        #expect([s[0], s[1], s[2]] == [1, -2, 300])
        #expect(AppleOnDeviceSpeech.buffer(Data()) == nil)
    }

    @Test func theLocaleIsTheVoiceLanguageElseTheMacs() {
        #expect(SpeechFallback.locale(voiceLanguage: "fr").identifier == "fr")
        #expect(SpeechFallback.locale(voiceLanguage: "") == Locale.current)
    }

    // MARK: - Through the session

    func session(_ r: FakeRecognizer?, mode: InputMode = .drive) -> (ClientSession, () -> [Envelope], () -> [ErrorEvent]) {
        var cfg = SessionConfig()
        cfg.mode = mode
        cfg.recordInputOnly = true
        cfg.inputTap = false
        cfg.captureEnabled = false
        cfg.onDeviceSpeech = r
        let s = ClientSession(config: cfg, overlay: OverlayController(model: BuddyModel(initialPointer: CGPoint(x: 0, y: 0))))
        var sent: [Envelope] = []
        var errors: [ErrorEvent] = []
        s.connection.sentTap = { sent.append($0) }
        s.events.error = { errors.append($0) }
        return (s, { sent }, { errors })
    }

    func audioError(_ s: ClientSession, fallback: Bool?) {
        var data: JSONValue = ["code": .string("audio"), "message": .string("No key for OpenAI speech. See Settings.")]
        if let fallback { data = ["code": .string("audio"), "message": data["message"]!, "speech_fallback": .bool(fallback)] }
        s.handle(Envelope(type: EventType.error, ts: 0, data: data))
    }

    func talk(_ s: ClientSession) {
        s.beginTalk()
        s.sendAudio(PCMChunker.littleEndian([100, -100, 200]), seq: 1)
        s.sendAudio(PCMChunker.littleEndian([50]), seq: 2)
        s.endAudio()
    }

    func waitFor(_ done: () -> Bool) async throws {
        for _ in 0..<200 where !done() { try await Task.sleep(nanoseconds: 5_000_000) }
    }

    @Test func aRecordingTheBrainCouldNotTranscribeIsSentAsTextFromAppleOnDevice() async throws {
        let r = FakeRecognizer()
        let (s, sent, errors) = session(r)
        talk(s)
        audioError(s, fallback: true)
        try await waitFor { sent().contains { $0.type == EventType.inputTextAppend } }
        let text = try #require(sent().last { $0.type == EventType.inputTextAppend })
        #expect(text.data["text"]?.string == "open safari")
        #expect(text.data["spoken"]?.bool == true)  // handled as speech: a stop word stops
        #expect(r.heard == [PCMChunker.littleEndian([100, -100, 200, 50])])  // the whole recording, once
        #expect(errors().isEmpty)
        #expect(s.talkPCM.isEmpty)  // not kept after use
    }

    @Test func whenAppleCannotHearItTheBrainsMessageShows() async throws {
        let (s, sent, errors) = session(FakeRecognizer(result: .failure(OnDeviceSpeechError.nothingHeard)))
        talk(s)
        audioError(s, fallback: true)
        try await waitFor { !errors().isEmpty }
        #expect(errors().map(\.message) == ["No key for OpenAI speech. See Settings."])
        #expect(!sent().contains { $0.type == EventType.inputTextAppend })
    }

    @Test func withoutTheBrainsFlagNothingIsTranscribedHere() {
        let r = FakeRecognizer()
        let (s, sent, errors) = session(r)
        talk(s)
        audioError(s, fallback: nil)
        #expect(errors().count == 1 && r.heard.isEmpty)
        #expect(!sent().contains { $0.type == EventType.inputTextAppend })
    }

    @Test func aClientWithoutTheRecognizerKeepsNoAudio() {
        let (s, _, errors) = session(nil)
        #expect(!s.capabilities.contains("audio.fallback_id"))
        talk(s)
        #expect(s.talkPCM.isEmpty)
        audioError(s, fallback: true)
        #expect(errors().count == 1)
    }

    @Test(arguments: ["stop", "restart", "new recording", "close", "discard", "Live", "Paused", "Listening", "normal"])
    func fallbackBelongsToTheRecordingThatStartedIt(_ edge: String) async {
        let r = FakeRecognizer()
        let (s, sent, errors) = session(r)
        if edge == "discard" { connected(s, echoesID: true) }
        defer { if edge == "discard" { s.close() } }
        let started = AsyncStream<Void>.makeStream()
        let resume = AsyncStream<Void>.makeStream()
        r.beforeResult = {
            started.continuation.yield(())
            for await _ in resume.stream { break }
        }
        let task = Task {
            defer { started.continuation.finish() }
            let error = ErrorEvent(code: "audio", message: "fixture", speech_fallback: true)
            await s.transcribeOnDevice(Data([1, 0]), after: error)
        }
        var ready = started.stream.makeAsyncIterator()
        let entered = await ready.next() != nil
        #expect(entered)
        switch edge {
        case "stop": s.userStop()
        case "restart":
            s.userStop()
            s.resumeInput()
        case "new recording": s.beginTalk()
        case "discard": s.discardAudio()
        case "Live": s.startLive()
        case "close": s.close()
        case "Paused", "Listening":
            s.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": .string(edge)]))
        default: break
        }
        resume.continuation.finish()
        await task.value
        let expected = edge == "normal" || edge == "Listening"
        #expect(sent().filter { $0.type == EventType.inputTextAppend }.count == (expected ? 1 : 0))
        #expect(s.saidOnDeviceNotice == expected)
        #expect(errors().isEmpty)
        if edge == "stop" || edge == "close" { #expect(s.stopped) }
    }

    private func connected(_ s: ClientSession, echoesID: Bool?) {
        var data: [String: JSONValue] = ["session": "fixture", "discard_audio": true]
        if let echoesID { data["speech_fallback_id"] = .bool(echoesID) }
        s.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: .object(data)))
        s.stateTimer?.invalidate()
    }

    private func fallback(_ s: ClientSession, id: String?, session: String? = "fixture") {
        var data: [String: JSONValue] = ["code": "audio", "message": "Earlier error", "speech_fallback": true]
        if let id { data["audio_end_id"] = .string(id) }
        s.handle(Envelope(type: EventType.error, session: session, ts: 1, data: .object(data)))
    }

    @Test(arguments: ["echo", "legacy", "declined"])
    func aFallbackCanTakeOnlyItsOwnCompletedRecordingOnce(_ peer: String) async throws {
        let r = FakeRecognizer()
        let (s, sent, errors) = session(r, mode: .drive)
        defer { s.close() }
        #expect(s.capabilities.contains("audio.fallback_id"))
        let required = peer == "echo"
        connected(s, echoesID: peer == "legacy" ? nil : required)
        talk(s)
        let first = try #require(sent().last { $0.type == EventType.inputAudioEnd })
        let second = PCMChunker.littleEndian([7, 8])
        s.beginTalk()
        s.sendAudio(second, seq: 3)
        let label = s.overlay?.model.labelText
        fallback(s, id: first.id)
        fallback(s, id: nil)
        #expect(s.talkPCM == second)
        #expect(s.endAudio())
        let end = try #require(sent().last { $0.type == EventType.inputAudioEnd })
        #expect(first.id != end.id && end.data["audio_end_id"] == nil)
        fallback(s, id: first.id)
        fallback(s, id: end.id, session: "other")
        if required {
            fallback(s, id: nil)
            fallback(s, id: end.id, session: nil)
        }
        #expect(s.talkPCM == second && errors().isEmpty)
        #expect(s.overlay?.model.labelText == label)

        fallback(s, id: required ? end.id : nil)
        #expect(s.talkPCM.isEmpty)
        fallback(s, id: first.id)
        fallback(s, id: end.id)
        try await waitFor { sent().contains { $0.type == EventType.inputTextAppend } }
        #expect(r.heard == [second] && errors().isEmpty)
        #expect(sent().filter { $0.type == EventType.inputTextAppend }.count == 1)
    }

    @Test(arguments: ["stop", "close", "discard", "Live", "Paused", "Listening"])
    func onlyAnUninterruptedReleaseRetainsItsFallback(_ edge: String) async throws {
        let r = FakeRecognizer()
        let (s, sent, errors) = session(r, mode: .drive)
        defer { if edge != "close" { s.close() } }
        connected(s, echoesID: true)
        talk(s)
        let end = try #require(sent().last { $0.type == EventType.inputAudioEnd })
        switch edge {
        case "stop":
            s.userStop()
            s.resumeInput()
        case "close": s.close()
        case "discard": s.discardAudio()
        case "Live": s.startLive()
        default: s.handle(Envelope(type: EventType.labelUpdated, ts: 1, data: ["label": .string(edge)]))
        }
        let valid = edge == "Listening"
        #expect(s.talkPCM.isEmpty == !valid)
        fallback(s, id: end.id)
        if valid { try await waitFor { sent().contains { $0.type == EventType.inputTextAppend } } }
        #expect(s.talkPCM.isEmpty && errors().isEmpty)
        #expect(sent().filter { $0.type == EventType.inputTextAppend }.count == (valid ? 1 : 0))
        #expect(r.heard.count == (valid ? 1 : 0))
    }

    @Test(arguments: ["holding", "ended", "other", "untagged", "invalid", "stopped again", "different session", "legacy"])
    func thePauseForAnEarlierLocalStopCannotEraseTheNextPress(_ edge: String) async throws {
        let r = FakeRecognizer()
        let (s, sent, _) = session(r, mode: .drive)
        defer { s.close() }
        connected(s, echoesID: edge == "legacy" ? nil : true)
        talk(s)
        let previous = try #require(sent().last { $0.type == EventType.inputAudioEnd })
        s.userStop()
        let stop = try #require(sent().last { $0.type == EventType.inputNack })
        s.resumeInput()
        let next = PCMChunker.littleEndian([7, 8])
        s.beginTalk()
        s.sendAudio(next, seq: 3)
        if edge != "holding" { #expect(s.endAudio()) }
        var data: [String: JSONValue] = ["label": "Paused"]
        if edge != "untagged" { data["nack_id"] = .string(edge == "other" ? previous.id : stop.id) }
        if edge == "invalid" { data["nack_id"] = .bool(true) }
        let session = edge == "different session" ? "other" : "fixture"
        s.handle(Envelope(type: EventType.labelUpdated, session: session, ts: 1, data: .object(data)))
        if edge == "holding" { #expect(s.endAudio()) }
        if edge == "stopped again" {
            s.handle(Envelope(type: EventType.labelUpdated, session: session, ts: 2, data: ["label": "Paused"]))
        }
        let end = try #require(sent().last { $0.type == EventType.inputAudioEnd })
        let valid = edge == "ended" || edge == "holding"
        fallback(s, id: previous.id)
        #expect(s.talkPCM == (valid ? next : Data()))
        fallback(s, id: end.id)
        if valid { try await waitFor { sent().contains { $0.type == EventType.inputTextAppend } } }
        #expect(r.heard == (valid ? [next] : []))
        #expect(sent().filter { $0.type == EventType.inputTextAppend }.count == (valid ? 1 : 0))
    }

    @Test func eachPushToTalkStartsAFreshCopy() {
        let (s, _, _) = session(FakeRecognizer())
        talk(s)
        s.beginTalk()
        #expect(s.talkPCM.isEmpty)
        s.sendAudio(PCMChunker.littleEndian([7]), seq: 3)
        #expect(s.talkPCM == PCMChunker.littleEndian([7]))
        s.endAudio()
        s.sendAudio(PCMChunker.littleEndian([8]), seq: 4)  // after release (Live streams this way): not kept
        #expect(s.talkPCM == PCMChunker.littleEndian([7]))
    }
}
