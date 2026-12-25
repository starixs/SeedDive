import Foundation

public struct SpeakerProfileFlow {
    public struct Status: Decodable, Equatable {
        public let runtime, modelsReady, enrolled, enabled, broken: Bool
        public let error: String
        public var available: Bool { runtime && modelsReady && !broken }
    }

    public enum Phase: Equatable {
        case idle, checking, preparing, recording, enrolling, toggling(Bool), deleting
    }

    public private(set) var phase = Phase.idle
    public private(set) var status: Status?
    public private(set) var progress = 0.0
    public private(set) var error: String?
    private var result: Status?

    public init() {}

    public mutating func begin(_ next: Phase) -> Bool {
        guard phase == .idle || (phase == .recording && next == .enrolling) else { return false }
        switch next {
        case .idle: return false
        case .checking: break
        case .preparing: guard status?.runtime == true else { return false }
        case .recording: guard status?.available == true else { return false }
        case .enrolling: guard phase == .recording else { return false }
        case .toggling(let on):
            guard let status, status.enrolled, !on || status.available else { return false }
        case .deleting: guard status?.enrolled == true || status?.broken == true else { return false }
        }
        phase = next
        result = nil
        error = nil
        progress = 0
        return true
    }

    public mutating func recorded(_ fraction: Double) {
        if phase == .recording { progress = min(1, max(0, fraction)) }
    }

    public mutating func receive(_ line: String) {
        guard phase != .idle else { return }
        if line.hasPrefix("error ") {
            error = String(line.dropFirst(6))
        } else if phase == .preparing, line.hasPrefix("progress "),
                  let value = Double(line.dropFirst(9)), (0...1).contains(value) {
            progress = value
        } else if line.first == "{" {
            let decoder = JSONDecoder()
            decoder.keyDecodingStrategy = .convertFromSnakeCase
            result = try? decoder.decode(Status.self, from: Data(line.utf8))
        }
    }

    @discardableResult public mutating func finish(success: Bool) -> Bool {
        defer { phase = .idle }
        guard success, error == nil, let result, !result.enabled || result.enrolled else {
            if phase == .checking { status = nil }
            error = error ?? "声纹操作未完成，请重试。"
            return false
        }
        status = result
        let confirmed: Bool
        switch phase {
        case .enrolling: confirmed = result.enrolled && !result.enabled
        case .toggling(let on): confirmed = result.enabled == on && result.enrolled
        case .deleting: confirmed = !result.enrolled && !result.broken
        default: return false
        }
        if !confirmed { error = "无法确认声纹变更，请刷新状态。" }
        return confirmed
    }

    public mutating func cancel() {
        if phase == .recording || phase == .preparing { phase = .idle }
    }
}
