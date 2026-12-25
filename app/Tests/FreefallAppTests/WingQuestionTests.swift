import AppKit
import FreefallCore
import Testing
@testable import FreefallClient
@testable import FreefallApp

/// No audio device, window server capture, input taps, account or network.
@MainActor
@Suite struct WingQuestionTests {
    private let mapping = Mapping(shotW: 400, shotH: 300,
        display: .init(id: 2, x: -800, y: 0, widthPt: 800, heightPt: 600, scale: 2))

    private func make(_ mode: InputMode = .drive) throws -> (IslandSession, ClientSession) {
        _ = NSApplication.shared
        let state = onboardingState()
        state.quietSessions = true
        state.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .notAsked) }
        state.recordReadiness = { _ in }
        state.tasks = []
        state.mode = mode
        state.onboarded = true
        var config = SessionConfig()
        config.mode = mode
        config.recordInputOnly = true
        config.captureMode = .screen
        config.captureEnabled = false
        config.inputTap = false
        let client = ClientSession(config: config)
        let packet = #"{"session":"wing","discard_audio":true}"#
        let event = try JSONDecoder().decode(SessionCreated.self, from: Data(packet.utf8))
        #expect(client.created(event))
        client.latest = mapping
        client.lastFrameSeq = 17
        client.history.record(seq: 17, ts: 0, changedRect: nil)
        client.noteScreenFrame()
        state.session = client
        state.status = .connected
        let session = IslandSession(state: state)
        session.send(.invoke)
        return (session, client)
    }

    @Test func approvingNeverConsumesTheTalkKeyRelease() throws {
        let (session, client) = try make(.background)
        defer { client.close() }
        let overlay = session.state.overlay.model
        var answers: [Bool] = []
        overlay.onConfirm = { _, approved in answers.append(approved) }
        session.state.listening = true
        overlay.requestConfirm(id: "during", summary: "Wait", countdown: 20)
        var sent: [Envelope] = []
        client.connection.sentTap = { sent.append($0) }
        session.send(.endSpeech)
        #expect(!session.state.listening && answers.isEmpty && overlay.confirm != nil)
        #expect(session.phase == .approval)
        #expect(sent.map(\.type) == [EventType.inputAudioEnd])
        struct Cancel: Decodable { let discard: Bool }
        #expect(try sent.first?.payload(Cancel.self).discard == true)
    }
}
