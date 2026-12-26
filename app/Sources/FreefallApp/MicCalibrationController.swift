import Foundation
import FreefallClient
import FreefallCore

@MainActor
final class MicCalibrationController: ObservableObject {
    nonisolated init() {}
    @Published private(set) var flow = MicCalibrationFlow()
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
    private let byteCount = 624_000
    private var uid = "default"
    private var name = ""
    private var enroll = false
    private var identity: [String] { ["--mic-uid", uid, "--mic-name", name] }

    func refresh() { run(.checking, ["status"] + identity) }

    func select(micUid: String, deviceName: String) {
        cancel()
        uid = micUid
        name = deviceName
        run(.selecting, ["select"] + identity)
    }

    func setMode(_ mode: MicCalibrationFlow.SensitivityMode) {
        run(.setting(mode), ["set-mode", mode.rawValue] + identity)
    }

    func delete() { run(.deleting, ["delete"] + identity) }

    func calibrate(device: UInt32?, micUid: String, deviceName: String, alsoEnrollSpeaker: Bool) {
        guard flow.begin(.recordingAmbient, micUid: micUid) else { return }
        uid = micUid
        name = deviceName
        enroll = alsoEnrollSpeaker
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
            DispatchQueue.main.asyncAfter(deadline: .now() + 18) { [weak self] in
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
        flow.recorded(pcm.count)
        if pcm.count == byteCount {
            let audio = pcm
            stopMic()
            let args = ["calibrate", "--rate", "24000", "--ambient-seconds", "3"] + identity
            run(.analyzing, args + (enroll ? ["--also-enroll-speaker"] : []), audio: audio)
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
        stopMic()
        if let process, process.isRunning { process.terminate() }
        process = nil
        flow.cancel()
    }

    private func run(_ phase: MicCalibrationFlow.Phase, _ args: [String], audio: Data? = nil) {
        guard flow.begin(phase, micUid: uid) else { return }
        let p = Process(), out = Pipe()
        let input = audio == nil ? nil : Pipe()
        do {
            let (path, arguments) = try tool(["mic-calibrate"] + args)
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
        DispatchQueue.main.asyncAfter(deadline: .now() + 18) { [weak self] in
            guard let self, self.process === p else { return }
            if p.isRunning { p.terminate() }
            self.process = nil
            self.flow.receive("error 麦克风操作超时，请重试。")
            self.flow.finish(success: false)
        }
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
