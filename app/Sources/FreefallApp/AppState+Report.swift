import Foundation
import FreefallClient
import FreefallCore

/// "Copy a report" (Settings > About, and the card that shows a problem).
/// What goes in, and what never does, is `DiagnosticReport`'s job; this
/// gathers the app's side of it.
extension AppState {
    /// The last 128 KB of each brain log, current first. Missing files are skipped.
    /// Uses `FileHandle.seek` via `ClientLogs.readTail(from:maxBytes:)` so large logs
    /// are never loaded whole into memory.
    func brainLogsForReport(maxBytes: Int = 128 * 1024) -> [(name: String, text: String)] {
        let urls = [brain.logURL] + BrainLogs.previous(brain.logURL)
        return urls.compactMap { url in
            guard let tail = ClientLogs.readTail(from: url, maxBytes: maxBytes) else { return nil }
            return (url.lastPathComponent, tail)
        }
    }

    func reportFacts(now: Date = Date()) -> DiagnosticReport.Facts {
        let p = BrainLaunch.provider(named: provider, edition: edition)
        let key = p.keyAccount.map { keyIsSaved($0) ? "saved" : (p.keyOptional ? "not-needed" : "missing") } ?? "not-needed"
        let brainState: String = switch status {
        case .off: "off"
        case .connecting: "connecting"
        case .connected: "connected"
        case .unreachable(let why): "unreachable (\(why))"
        }
        let last = tasks.first.map {
            DiagnosticReport.LastTask(state: $0.state, mode: $0.mode, steps: $0.steps.count, seconds: $0.duration)
        }
        let mediaStats = session.map { s in
            DiagnosticReport.MediaStats(
                sentFrames: s.connection.sentFrames,
                droppedFrames: s.connection.droppedFrames,
                sentEvents: s.connection.sentEvents
            )
        } ?? lastSessionMediaStats
        let finalReviewStats = session?.finalReviewGate.stats ?? lastSessionFinalReviewStats
        return DiagnosticReport.Facts(
            appVersion: StarDive.version, macOS: ProcessInfo.processInfo.operatingSystemVersionString,
            macModel: Self.macModel(), mode: mode.rawValue, captureMode: captureMode.rawValue,
            provider: provider, model: model, modelKey: key, brain: "\(brainState) at \(brainURL)",
            permissions: currentPermissions(now: now), lastTask: last,
            lastProblem: answerIsProblem ? answer : nil,
            mediaStats: mediaStats,
            finalReviewStats: finalReviewStats)
    }

    /// The report text. Saved keys and runtime owner tokens are read only to
    /// remove them from it: every saved key, not only the current brain's,
    /// since brain.1-3.log may come from a brain that used another provider.
    func diagnosticReport() -> String {
        var secrets = Array(brainKeys(BrainLaunch.everyKeyAccount(stored: savedKeyAccounts())).values)
        if let token = brain.currentOwnerToken, !token.isEmpty {
            secrets.append(token)
        }
        if let token = session?.config.ownerToken, !token.isEmpty {
            secrets.append(token)
        }
        let logs = brainLogsForReport() + clientLogs.logsForReport()
        return DiagnosticReport.text(reportFacts(), logs: logs, secrets: secrets)
    }

    func copyReport() {
        answerNote = pasteboard.write(diagnosticReport()) ? "Report copied" : "Could not copy"
    }

    static func macModel() -> String {
        var size = 0
        guard sysctlbyname("hw.model", nil, &size, nil, 0) == 0, size > 0 else { return "unknown" }
        var bytes = [CChar](repeating: 0, count: size)
        guard sysctlbyname("hw.model", &bytes, &size, nil, 0) == 0 else { return "unknown" }
        return String(cString: bytes)
    }
}
