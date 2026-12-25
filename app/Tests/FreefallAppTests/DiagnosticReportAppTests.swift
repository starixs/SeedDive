import Foundation
import FreefallClient
import FreefallCore
import Testing
@testable import FreefallApp

private final class CapturePasteboard: PasteboardWriting {
    var text: String?
    func write(_ text: String) -> Bool {
        self.text = text
        return true
    }
}

@MainActor
private func reportState(logDir: URL) -> (AppState, CapturePasteboard) {
    KeychainStore.service = "com.starixs.StarDive.report-tests"
    let suite = "com.starixs.StarDive.report-tests"
    let store = UserDefaults(suiteName: suite)!
    store.removePersistentDomain(forName: suite)
    let s = AppState(store: store, edition: .openSource)
    s.keyIsSaved = { _ in true }
    s.brainKeys = { _ in ["OPENAI_API_KEY": "sk-proj-reportsecret1234567890"] }
    s.provider = "OpenAI"
    s.model = "gpt-6-luna"
    s.readPermissions = { .init(screenRecording: true, accessibility: true, microphone: .allowed) }
    s.brain.logURL = logDir.appendingPathComponent("brain.log")
    let board = CapturePasteboard()
    s.pasteboard = board
    return (s, board)
}

/// The brain stopped on an error and restarted: the report still carries
/// that error from brain.1.log, and never the request, the key or the
/// model's words about the screen.
@MainActor @Test func copyAReportCarriesTheLastErrorButNoRequestKeyOrScreenText() throws {
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent("report-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: dir) }
    let (s, board) = reportState(logDir: dir)
    try "task 1 done: Paid Dana 420 dollars on the bank page\nImportError: python-socks is required\n"
        .write(to: s.brain.logURL, atomically: true, encoding: .utf8)
    BrainLogs.rotate(s.brain.logURL)  // what a restart does
    try "brain listening on ws://127.0.0.1:8765\n".write(to: s.brain.logURL, atomically: true, encoding: .utf8)
    s.tasks = [TaskRecord(id: "a", title: "pay Dana 420 dollars", state: "done", started: Date(timeIntervalSinceNow: -3),
                          ended: Date(), mode: "background")]
    s.answer = "Model call failed (openai:gpt-6-luna): key sk-proj-reportsecret1234567890 refused"
    s.answerIsProblem = true

    s.copyReport()
    let text = try #require(board.text)
    #expect(s.answerNote == "Report copied")
    #expect(text.contains("Model: OpenAI / gpt-6-luna, key: saved"))
    #expect(text.contains("Last task: done, background mode, 0 steps"))
    #expect(text.contains("--- brain.log: 1 lines kept, 0 left out ---"))
    #expect(text.contains("--- brain.1.log: 2 lines kept, 0 left out ---"))
    #expect(text.contains("ImportError: python-socks is required"))
    #expect(text.contains("Last problem: Model call failed (openai:gpt-6-luna): key [redacted] refused"))
    #expect(!text.contains("sk-proj-reportsecret"))
    #expect(!text.contains("Dana"), "neither the request nor the model's summary")
}

@MainActor @Test func copyAReportIncludesSanitizedPerStepAgentTraces() throws {
    let dir = FileManager.default.temporaryDirectory.appendingPathComponent("report-trace-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: dir) }
    let (s, board) = reportState(logDir: dir)
    let step1 = "agent.trace ts=2026-12-25T06:40:01Z agent=skydive sid=0123abcd turn=1 step=1 idx=0 ev=step in=voice mode=drive tier=cruise inspect_src=none hires=none src=1280x800 sent=1088x704 tiles=748 verbs=inspect ctrl=inspect rcpt=scheduled_inspect ttft_ms=35 dur_ms=90"
    let step2 = "agent.trace ts=2026-12-25T06:40:02Z agent=skydive sid=0123abcd turn=1 step=2 idx=1 ev=step in=voice mode=drive tier=inspect inspect_src=model hires=ok src=2048x1280 sent=1792x1120 tiles=1960 verbs=click ctrl=observe rcpt=dispatched ttft_ms=42 dur_ms=130"
    try """
        brain listening on ws://127.0.0.1:8765
        \(step1)
        \(step2)
        unallowlisted private utterance about Dana
        """.write(to: s.brain.logURL, atomically: true, encoding: .utf8)

    s.copyReport()
    let text = try #require(board.text)
    #expect(text.contains("--- brain.log: 3 lines kept, 1 left out ---"))
    #expect(text.contains(step1))
    #expect(text.contains(step2))
    #expect(!text.contains("Dana"))
}
