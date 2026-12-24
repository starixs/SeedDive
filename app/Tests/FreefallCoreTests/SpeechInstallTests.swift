import Testing
@testable import FreefallCore

/// Mutating calls, for #expect (which cannot call one on a value).
private func begin(_ s: inout SpeechInstall, _ id: String) -> Bool { s.begin(id) }
private func ended(_ s: inout SpeechInstall) -> String? { s.ended() }

/// The on-device speech installer's states, fed with the lines the brain's
/// `speech-model` command prints. No model, no download.
@Suite struct SpeechInstallTests {
    @Test func nothingDownloadsUntilPickedThenProgressThenReady() {
        var s = SpeechInstall()
        #expect(s.working == nil)
        for m in LocalSpeechModel.all { s.status(line: "\(m.id) missing") }
        #expect(s.installed.isEmpty)
        #expect(s.state("sensevoice:small") == .missing)

        #expect(begin(&s, "sensevoice:small"))
        #expect(s.progress("sensevoice:small") == 0)
        #expect(!begin(&s, "qwen3-asr:1.7b"))  // one at a time
        s.install(line: "progress 0.25")
        s.install(line: "progress 0.68")
        s.install(line: "progress 0.5")  // never goes back
        #expect(s.progress("sensevoice:small") == 0.68)
        s.status(line: "sensevoice:small missing")  // a status refresh does not reset a running download
        #expect(s.progress("sensevoice:small") == 0.68)
        s.install(line: "ready")
        #expect(ended(&s) == "sensevoice:small")
        #expect(s.working == nil)
        #expect(s.installed == ["sensevoice:small"])
        #expect(!begin(&s, "sensevoice:small"))  // already here: never downloaded again
    }

    @Test func bundledModelsCountAsInstalledAndCannotBeRedownloaded() {
        var s = SpeechInstall()
        s.status(line: "sensevoice:small bundled")
        s.status(line: "qwen3-asr:1.7b unsupported")
        #expect(s.state("sensevoice:small") == .bundled)
        #expect(s.state("sensevoice:small").isReady)
        #expect(s.installed == ["sensevoice:small"])
        #expect(!begin(&s, "sensevoice:small"))
        #expect(!begin(&s, "qwen3-asr:1.7b"))
    }

    @Test func aHashMismatchFailsAndCanBeRetried() {
        var s = SpeechInstall()
        #expect(begin(&s, "sensevoice:small"))
        s.install(line: "progress 0.4")
        s.install(line: "error The downloaded file model.int8.onnx is not the expected one. Try again.")
        #expect(ended(&s) == nil)
        #expect(s.state("sensevoice:small") == .failed("The downloaded file model.int8.onnx is not the expected one. Try again."))
        #expect(begin(&s, "sensevoice:small"))  // Try again
    }

    @Test func aDownloadThatStopsEarlyIsAFailure() {
        var s = SpeechInstall()
        #expect(begin(&s, "qwen3-asr:1.7b"))
        s.install(line: "progress 0.1")
        #expect(ended(&s) == nil)  // the tool exited without "ready"
        #expect(s.state("qwen3-asr:1.7b") == .failed(tr("下载已中断，请重试。", "The download stopped. Try again.")))
    }

    @Test func cancelLeavesTheModelMissing() {
        var s = SpeechInstall()
        #expect(begin(&s, "qwen3-asr:1.7b"))
        s.install(line: "progress 0.3")
        s.cancel()
        #expect(s.working == nil)
        #expect(s.state("qwen3-asr:1.7b") == .missing)
        #expect(ended(&s) == nil)  // a late end after cancel changes nothing
        #expect(s.state("qwen3-asr:1.7b") == .missing)
        s.install(line: "ready")  // nor a late line
        #expect(s.state("qwen3-asr:1.7b") == .missing)
    }

    @Test func unknownModelsAndLinesAreIgnored() {
        var s = SpeechInstall()
        #expect(!begin(&s, "whisper:huge"))
        s.status(line: "whisper:huge ready")
        s.status(line: "garbage")
        #expect(s.states.isEmpty)
    }

    @Test func theDefaultIsTheBrainsDefault() {
        #expect(LocalSpeechModel.named(LocalSpeechModel.defaultID)?.isDefault == true)
        #expect(LocalSpeechModel.all.filter(\.isDefault).count == 1)
    }
}
