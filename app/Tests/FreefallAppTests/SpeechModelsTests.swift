import Foundation
import FreefallCore
import Testing
@testable import FreefallApp

/// The installer onboarding and Settings share, driven by a fake
/// `speech-model` tool that prints fixed lines. No brain, no model, no download.
@MainActor
@Suite(.serialized) struct SpeechModelsTests {
    let dir: URL

    init() throws {
        dir = FileManager.default.temporaryDirectory.appendingPathComponent("ffspeech-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    }

    /// A tool that answers `speech-model status|install <id>` with `script`.
    func models(_ script: String) throws -> SpeechModels {
        let tool = dir.appendingPathComponent("tool").path
        try ("#!/bin/sh\n" + script + "\n").write(toFile: tool, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: tool)
        let m = SpeechModels()
        m.tool = { (tool, $0) }
        return m
    }

    func wait(_ m: SpeechModels, until done: @escaping () -> Bool) async {
        for _ in 0..<500 where !done() { try? await Task.sleep(nanoseconds: 20_000_000) }
    }

    @Test func installReportsProgressAndHandsBackTheReadyModel() async throws {
        let m = try models("""
        case "$2" in
          status) echo "parakeet:v3 missing"; echo "whisper:small ready";;
          install) echo "progress 0.5"; sleep 0.2; echo "progress 1"; echo ready;;
        esac
        """)
        m.refresh()
        await wait(m) { m.state("whisper:small") == .ready }
        #expect(m.state("parakeet:v3") == .missing)
        var picked: String?
        // The status run may still be finishing: one tool at a time, so retry until it is accepted.
        for _ in 0..<250 where m.working == nil && picked == nil {
            m.install("parakeet:v3") { picked = "parakeet:v3" }
            if m.working == nil { try? await Task.sleep(nanoseconds: 20_000_000) }
        }
        #expect(m.working == "parakeet:v3" || picked == "parakeet:v3")
        await wait(m) { picked != nil }
        #expect(picked == "parakeet:v3")
        #expect(m.state("parakeet:v3") == .ready)
        #expect(m.working == nil)
    }

    @Test func aRejectedHashIsShownAndNothingIsSelected() async throws {
        let m = try models(#"echo "progress 0.9"; echo "error The downloaded file vocab.txt is not the expected one. Try again."; exit 1"#)
        var picked = false
        m.install("whisper:small") { picked = true }
        await wait(m) { m.working == nil }
        #expect(!picked)
        #expect(m.state("whisper:small") == .failed("The downloaded file vocab.txt is not the expected one. Try again."))
    }

    @Test func cancelStopsTheToolAndTheModelIsMissing() async throws {
        let m = try models(#"echo "progress 0.1"; exec sleep 30"#)
        var picked = false
        m.install("whisper:turbo") { picked = true }
        await wait(m) { m.state("whisper:turbo") == .downloading(0.1) }
        m.cancel()
        #expect(m.working == nil)
        #expect(m.state("whisper:turbo") == .missing)
        try? await Task.sleep(nanoseconds: 200_000_000)
        #expect(!picked)
        #expect(m.state("whisper:turbo") == .missing)
    }

    @Test func appStateOwnedInstallAutoSelectsAfterViewLeavesAndIgnoresMidDownloadRefresh() async throws {
        let tool = dir.appendingPathComponent("app-tool").path
        try """
        #!/bin/sh
        case "$2" in
          status) echo "whisper:small missing";;
          install) echo "progress 0.5"; sleep 0.25; echo "progress 1"; echo ready;;
        esac
        """.write(toFile: tool, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: tool)

        let state = onboardingState()
        state.speechModel = ""
        state.speechModels.tool = { (tool, $0) }

        do {
            let section = SpeechRecognitionSection(state: state)
            #expect(section.models === state.speechModels)
            state.installSpeechModel("whisper:small")
        }
        // View is gone (switched tab / closed window); refresh must not disrupt the download.
        state.speechModels.refresh()
        await wait(state.speechModels) { state.speechModel == "whisper:small" }
        #expect(state.speechModel == "whisper:small")
        #expect(state.speechModels.state("whisper:small") == .ready)
    }

    @Test func chineseMismatchNoteWarnsForEuropeanModelsOnlyWhenChineseExpected() {
        #expect(SpeechRecognitionSection.chineseMismatchNote(modelID: "parakeet:v3", voiceLanguage: "", chineseUI: true)?.contains("不支持中文") == true)
        #expect(SpeechRecognitionSection.chineseMismatchNote(modelID: "canary:180m-flash", voiceLanguage: "", chineseUI: true)?.contains("不支持中文") == true)
        #expect(SpeechRecognitionSection.chineseMismatchNote(modelID: "parakeet:v3", voiceLanguage: "zh", chineseUI: false)?.contains("cannot recognize Chinese") == true)
        #expect(SpeechRecognitionSection.chineseMismatchNote(modelID: "parakeet:v3", voiceLanguage: "en", chineseUI: true) == nil)
        #expect(SpeechRecognitionSection.chineseMismatchNote(modelID: "parakeet:v3", voiceLanguage: "", chineseUI: false) == nil)
        #expect(SpeechRecognitionSection.chineseMismatchNote(modelID: "whisper:small", voiceLanguage: "", chineseUI: true) == nil)
        #expect(SpeechRecognitionSection.chineseMismatchNote(modelID: "whisper:turbo", voiceLanguage: "zh", chineseUI: true) == nil)
        #expect(SpeechRecognitionSection.chineseMismatchNote(modelID: "", voiceLanguage: "zh", chineseUI: true) == nil)
    }
}
