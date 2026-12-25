import Foundation

public struct MicCalibrationFlow {
    public enum SensitivityMode: String, Decodable { case quiet, auto, nearfield }

    public struct Status: Decodable, Equatable {
        public let micUid, deviceName: String
        public let sensitivityMode: SensitivityMode
        public let calibrated: Bool
        public let snrDb: Double
        public let diagnosis: String
        public let speakerUpdated: Bool
        public let speakerNote: String
    }

    public enum Phase: Equatable {
        case idle, checking, selecting, setting(SensitivityMode), deleting
        case recordingAmbient, recordingSpeech, analyzing
    }

    public private(set) var phase = Phase.idle
    public private(set) var status: Status?
    public private(set) var progress = 0.0
    public private(set) var error: String?
    private var result: Status?
    private var uid = ""

    public init() {}

    public mutating func begin(_ next: Phase, micUid: String) -> Bool {
        switch next {
        case .idle, .recordingSpeech: return false
        case .analyzing:
            guard phase == .recordingSpeech, progress == 1, uid == micUid else { return false }
        default: guard phase == .idle else { return false }
        }
        if status?.micUid != micUid { status = nil }
        uid = micUid
        phase = next
        progress = 0
        error = nil
        result = nil
        return true
    }

    public mutating func recorded(_ bytes: Int) {
        guard phase == .recordingAmbient || phase == .recordingSpeech else { return }
        if bytes >= 144_000 {
            phase = .recordingSpeech
            progress = min(1, Double(bytes - 144_000) / 480_000)
        } else if phase == .recordingAmbient {
            progress = Double(max(0, bytes)) / 144_000
        }
    }

    public mutating func receive(_ line: String) {
        guard phase != .idle else { return }
        if line.hasPrefix("error ") {
            error = String(line.dropFirst(6))
            return
        }
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        result = try? decoder.decode(Status.self, from: Data(line.utf8))
    }

    @discardableResult public mutating func finish(success: Bool) -> Bool {
        guard phase != .idle else { return false }
        defer { phase = .idle }
        if success, error == nil, let result, result.micUid == uid {
            let confirmed: Bool
            switch phase {
            case .checking, .selecting: confirmed = true
            case .setting(let mode): confirmed = mode == result.sensitivityMode
            case .analyzing: confirmed = result.calibrated
            case .deleting: confirmed = !result.calibrated
            default: confirmed = false
            }
            if confirmed {
                status = result
                return true
            }
        }
        error = error ?? "无法确认麦克风状态，请重试。"
        return false
    }

    public mutating func cancel() {
        phase = .idle
        result = nil
        progress = 0
        error = nil
    }
}
