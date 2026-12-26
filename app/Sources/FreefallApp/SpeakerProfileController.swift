import Foundation
import FreefallClient
import FreefallCore

@MainActor
final class SpeakerProfileController: ObservableObject {
    nonisolated init() {}
    @Published private(set) var flow = SpeakerProfileFlow()
    var tool: ([String]) throws -> (String, [String]) = {
        let command = try BrainProcess.tool($0)
        return (command.executable, command.arguments)
    }
    var makeMic: () -> MicrophoneStreaming = { MicStreamer() }
    var changed: () -> Void = {}
    private var process: Process?
    private var mic: MicrophoneStreaming?
    private var recordingID: UUID?
    private var pcm = Data()
    private let byteCount = 24_000 * 2 * 10

    func refresh() { run(.checking, ["status"]) }
    func prepare() { run(.preparing, ["prepare"]) }
    func toggle(_ on: Bool) { run(.toggling(on), ["toggle", on ? "on" : "off"]) }
    func delete() { run(.deleting, ["delete"]) }

    func record(device: UInt32?) {
        guard flow.begin(.recording) else { return }
        let input = makeMic()
        let id = UUID()
        recordingID = id
        mic = input
        input.deviceID = device
        input.onChunk = { [weak self] data in
            DispatchQueue.main.async {
                guard let self, self.recordingID == id else { return }
                self.accept(data)
            }
        }
        input.onFailure = { [weak self] _ in
            DispatchQueue.main.async {
                guard let self, self.recordingID == id else { return }
                self.micFailed()
            }
        }
        do {
            try input.start()
            DispatchQueue.main.asyncAfter(deadline: .now() + 15) { [weak self] in
                guard let self, self.recordingID == id else { return }
                self.micFailed()
            }
        } catch { micFailed() }
    }

    private func micFailed() {
        stopMic()
        flow.receive("error " + tr("请检查麦克风和录音权限后重试。", "Check your microphone and recording permissions."))
        flow.finish(success: false)
    }

    private func accept(_ data: Data) {
        pcm.append(data.prefix(byteCount - pcm.count))
        flow.recorded(Double(pcm.count) / Double(byteCount))
        if pcm.count == byteCount {
            let audio = pcm
            stopMic()
            run(.enrolling, ["enroll", "--rate", "24000"], audio: audio)
        }
    }

    private func stopMic() {
        let input = mic
        recordingID = nil
        mic = nil
        input?.onChunk = nil
        input?.onFailure = nil
        input?.stop()
        pcm = Data()
    }

    func cancel() {
        switch flow.phase {
        case .recording: stopMic()
        case .preparing:
            if let process, process.isRunning { process.terminate() }
            process = nil
        default: return
        }
        flow.cancel()
    }

    private func run(_ phase: SpeakerProfileFlow.Phase, _ args: [String], audio: Data? = nil) {
        guard flow.begin(phase) else { return }
        let p = Process(), out = Pipe()
        let input = audio == nil ? nil : Pipe()
        do {
            let (path, arguments) = try tool(["speaker-profile"] + args)
            p.executableURL = URL(fileURLWithPath: path)
            p.arguments = arguments
            p.standardOutput = out
            p.standardError = FileHandle.nullDevice
            p.standardInput = input ?? FileHandle.nullDevice
            try p.run()
        } catch {
            flow.finish(success: false)
            return
        }
        process = p
        DispatchQueue.global().async { [weak self] in
            var sent = true
            if let input, let audio {
                let writer = input.fileHandleForWriting
                _ = fcntl(writer.fileDescriptor, F_SETNOSIGPIPE, 1)
                do { try writer.write(contentsOf: audio) } catch { sent = false }
                try? writer.close()
            }
            var buffer = Data()
            while case let chunk = out.fileHandleForReading.availableData, !chunk.isEmpty {
                buffer.append(chunk)
                while let newline = buffer.firstIndex(of: 10) {
                    let line = String(decoding: buffer[..<newline], as: UTF8.self)
                    buffer.removeSubrange(...newline)
                    DispatchQueue.main.async { [weak self] in
                        guard let self, self.process === p else { return }
                        self.flow.receive(line)
                    }
                }
            }
            p.waitUntilExit()
            let success = sent && p.terminationStatus == 0
            DispatchQueue.main.async { [weak self] in
                guard let self, self.process === p else { return }
                self.process = nil
                if self.flow.finish(success: success) { self.changed() }
            }
        }
    }
}
