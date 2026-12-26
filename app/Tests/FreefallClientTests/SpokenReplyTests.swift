import AVFoundation
import Foundation
import Testing
@testable import FreefallClient

/// Spoken replies: the on-device voice renders real audio for a `say` line.
/// Rendered to buffers with AVSpeechSynthesizer.write, never played.
/// FREEFALL_REPLY_WAV=<path> also writes the audio to a WAV there, so a
/// speech-to-text check can compare it with the reply text (README: Voice that stays on your Mac).
@Suite struct SpokenReplyTests {
    static let reply = "I typed hello"

    // The delegate and empty-buffer completion paths follow StoneHub's
    // Freefall #1914 (5699b27). Bound the wait even if neither arrives.
    private final class Render: NSObject, AVSpeechSynthesizerDelegate, @unchecked Sendable {
        enum Failure: Error, Equatable { case timedOut }
        private let lock = NSLock()
        private var done: CheckedContinuation<Void, Error>?
        private var timeout: Task<Void, Error>?
        private var frames = 0, rate = 0.0
        private var peak: Float = 0
        private var file: AVAudioFile?

        func start(_ continuation: CheckedContinuation<Void, Error>, limit: Duration) {
            lock.withLock {
                done = continuation
                timeout = Task { [weak self] in
                    try await Task.sleep(for: limit)
                    self?.finish(Failure.timedOut)
                }
            }
        }

        func finish(_ error: Error? = nil) {
            let continuation = lock.withLock {
                let pending = done
                done = nil
                timeout?.cancel()
                timeout = nil
                file = nil  // Finalize the WAV before the waiting test reads it.
                return pending
            }
            if let error { continuation?.resume(throwing: error) }
            else { continuation?.resume() }
        }

        func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) { finish() }
        func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
            finish(CancellationError())
        }

        func append(_ buffer: AVAudioBuffer, to path: String?) {
            guard let pcm = buffer as? AVAudioPCMBuffer, pcm.frameLength > 0 else { return finish() }
            lock.withLock {
                guard done != nil else { return }
                frames += Int(pcm.frameLength)
                rate = pcm.format.sampleRate
                if let ch = pcm.floatChannelData?[0] {
                    for i in 0..<Int(pcm.frameLength) { peak = max(peak, abs(ch[i])) }
                } else if let ch = pcm.int16ChannelData?[0] {
                    for i in 0..<Int(pcm.frameLength) { peak = max(peak, abs(Float(ch[i]) / 32768)) }
                }
                if let path {
                    if file == nil {
                        file = try? AVAudioFile(forWriting: URL(fileURLWithPath: path), settings: pcm.format.settings,
                                                commonFormat: pcm.format.commonFormat, interleaved: pcm.format.isInterleaved)
                    }
                    try? file?.write(from: pcm)
                }
            }
        }

        var summary: (frames: Int, rate: Double, peak: Float) { lock.withLock { (frames, rate, peak) } }
    }

    @MainActor
    static func render(
        _ u: AVSpeechUtterance,
        to path: String?,
        limit: Duration = .seconds(15),
        using provided: AVSpeechSynthesizer? = nil
    ) async throws -> (frames: Int, rate: Double, peak: Float) {
        let synth = provided ?? AVSpeechSynthesizer()
        let render = Render()
        synth.delegate = render
        defer {
            synth.delegate = nil
            _ = synth.stopSpeaking(at: .immediate)
            withExtendedLifetime((synth, render)) {}
        }
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { done in
                render.start(done, limit: limit)
                guard !Task.isCancelled else { return render.finish(CancellationError()) }
                synth.write(u) { [weak render] buffer in render?.append(buffer, to: path) }
            }
        } onCancel: {
            render.finish(CancellationError())
        }
        try Task.checkCancellation()
        return render.summary
    }

    @MainActor @Test func unusedVoicesDoNotStartTheSystemSynthesizer() throws {
        let settings = SpeechSettings(enabled: true, engine: .openai)
        let local = try #require(Speech.make(settings, openAIKey: { nil }) as? SystemSpeech)
        let cloud = try #require(Speech.make(settings, openAIKey: { "fixture" }) as? OpenAISpeech)
        let fallback = try #require(cloud.fallback as? SystemSpeech)
        for engine in [local, fallback] {
            engine.speak(" \n ")
            _ = try #require(engine.utterance(Self.reply))
            engine.stop()
            let controller: AVSpeechSynthesizer? = engine.synth
            #expect(controller == nil)
        }
        cloud.stop()
        let afterStop: AVSpeechSynthesizer? = fallback.synth
        #expect(afterStop == nil)
    }

    @Test func onDeviceVoiceRendersTheReply() async throws {
        let speech = SystemSpeech()
        #expect(speech.utterance("   ") == nil)  // a blank line is never spoken
        let u = try #require(speech.utterance("  \(Self.reply)\n"))
        #expect(u.speechString == Self.reply)
        let out = ProcessInfo.processInfo.environment["FREEFALL_REPLY_WAV"]
        let r = try await Self.render(u, to: out)
        #expect(r.rate > 0)
        let seconds = Double(r.frames) / r.rate
        // Three words at normal speed: well under a second is silence or a
        // stub, several seconds a stuck voice.
        #expect(seconds > 0.4 && seconds < 5, "rendered \(seconds) s")
        #expect(r.peak > 0.05, "peak \(r.peak): the audio is not silent")
    }

    private final class ObservedSynth: AVSpeechSynthesizer {
        var withholdBuffers = false
        var cancelDuringWrite = false
        var beganWriting = false
        var clearedDelegate = false
        var stoppedWithDelegateDetached = false

        override var delegate: (any AVSpeechSynthesizerDelegate)? {
            didSet {
                if delegate == nil { clearedDelegate = true }
            }
        }

        override func stopSpeaking(at boundary: AVSpeechBoundary) -> Bool {
            stoppedWithDelegateDetached = delegate == nil && boundary == .immediate
            return super.stopSpeaking(at: boundary)
        }

        override func write(_ utterance: AVSpeechUtterance,
                            toBufferCallback callback: @escaping AVSpeechSynthesizer.BufferCallback) {
            beganWriting = true
            if cancelDuringWrite {
                // Exercise onCancel after the continuation and delegate are installed.
                withUnsafeCurrentTask { $0?.cancel() }
                return
            }
            if !withholdBuffers { super.write(utterance, toBufferCallback: callback) }
        }

        func checkCleanup() {
            #expect(delegate == nil)
            #expect(clearedDelegate)
            #expect(stoppedWithDelegateDetached)
            #expect(beganWriting)
        }
    }

    @MainActor @Test func renderClearsDelegateAndStopsOnSuccessCancelAndTimeout() async throws {
        let speech = SystemSpeech()
        let wav = FileManager.default.temporaryDirectory.appendingPathComponent("spoken-reply-\(UUID().uuidString).wav")
        defer { try? FileManager.default.removeItem(at: wav) }

        let okSynth = ObservedSynth()
        let okUtterance = try #require(speech.utterance(Self.reply))
        let r = try await Self.render(okUtterance, to: wav.path, using: okSynth)
        #expect(r.frames > 0)
        #expect(try AVAudioFile(forReading: wav).length == Int64(r.frames))
        okSynth.checkCleanup()

        let cancelSynth = ObservedSynth()
        cancelSynth.cancelDuringWrite = true
        let cancelUtterance = try #require(speech.utterance(Self.reply))
        let task = Task {
            try await Self.render(cancelUtterance, to: nil, using: cancelSynth)
        }
        await #expect(throws: CancellationError.self) {
            _ = try await task.value
        }
        cancelSynth.checkCleanup()

        let timeoutSynth = ObservedSynth()
        timeoutSynth.withholdBuffers = true
        let timeoutUtterance = try #require(speech.utterance(Self.reply))
        await #expect(throws: Render.Failure.timedOut) {
            _ = try await Self.render(timeoutUtterance, to: nil, limit: .milliseconds(1), using: timeoutSynth)
        }
        timeoutSynth.checkCleanup()
    }

    @MainActor @Test func renderCompletesOnceOnDelegateFinish() async throws {
        let synth = AVSpeechSynthesizer()
        let u = AVSpeechUtterance(string: Self.reply)
        let render = Render()
        try await withCheckedThrowingContinuation { done in
            render.start(done, limit: .seconds(5))
            render.speechSynthesizer(synth, didFinish: u)
            render.speechSynthesizer(synth, didFinish: u)
            render.speechSynthesizer(synth, didCancel: u)
        }
    }
}
