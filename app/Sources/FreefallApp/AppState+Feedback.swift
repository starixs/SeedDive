import Foundation
import FreefallClient
import FreefallCore

/// Dual-edition user feedback execution helpers on `AppState`:
/// - Official builds submit directly to Raixis (`POST /api/feedback/bug`) via `stardive feedback --stdin --json`.
/// - Open-source builds copy redacted diagnostics and open prefilled GitHub issue URLs with zero remote upload.
extension AppState {
    var raixisProfileEmail: String {
        if case .signedIn(let profile) = raixisStatus {
            return profile.email.trimmingCharacters(in: .whitespacesAndNewlines)
        }
        return ""
    }

    func compactDiagnosticReportForFeedback() -> String {
        UserFeedback.compactDiagnosticReport(diagnosticReport())
    }

    /// Copies the redacted diagnostic report to the pasteboard and opens the prefilled GitHub Bug Issue template.
    /// Returns `(copied, opened)`.
    @discardableResult
    func openGitHubBugReport(context: UserFeedback.Context? = nil) -> (copied: Bool, opened: Bool) {
        let copied = pasteboard.write(diagnosticReport())
        let modeText = context?.prefilledMode ?? mode.rawValue
        let url = UserFeedback.GitHub.bugReportURL(
            appVersion: StarDive.version,
            osVersion: ProcessInfo.processInfo.operatingSystemVersionString,
            mode: modeText,
            provider: provider,
            model: model
        )
        let opened = openExternalURL(url)
        return (copied, opened)
    }

    @discardableResult
    func openGitHubFeatureRequest() -> Bool {
        openExternalURL(UserFeedback.GitHub.featureRequestURL)
    }

    @discardableResult
    func openGitHubSecurityAdvisory() -> Bool {
        openExternalURL(UserFeedback.GitHub.securityAdvisoryURL)
    }

    /// Submits structured feedback to the Raixis backend via `stardive feedback --stdin --json`.
    func submitFeedback(
        draft: UserFeedback.Draft,
        context: UserFeedback.Context,
        completion: @escaping (UserFeedback.SubmissionResult) -> Void
    ) {
        guard !feedbackSubmitting else { return }
        let fullReport = draft.includeDiagnostics ? diagnosticReport() : nil
        let built = UserFeedback.buildRaixisPayload(
            draft: draft,
            context: context,
            appVersion: StarDive.version,
            macOS: ProcessInfo.processInfo.operatingSystemVersionString,
            diagnosticReport: fullReport
        )
        let payload: UserFeedback.RaixisPayload
        switch built {
        case .success(let value):
            payload = value
        case .failure(let err):
            completion(.failed(err.message))
            return
        }

        let encoded: Data
        do {
            encoded = try JSONEncoder().encode(payload)
        } catch {
            completion(.failed(tr("无法编码反馈内容，请重试。", "Could not encode feedback payload. Please try again.")))
            return
        }

        let token = UUID()
        feedbackOpToken = token
        feedbackSubmitting = true
        var finished = false
        let cancel = runRaixisFeedbackCLI(["feedback", "--stdin", "--json"], encoded, 45) { [weak self] code, stdout, stderr, timedOut in
            finished = true
            guard let self, self.feedbackOpToken == token else { return }
            self.feedbackCancel = nil
            self.feedbackSubmitting = false
            let result = UserFeedback.parseCLIResponse(exitCode: code, stdout: stdout, stderr: stderr, timedOut: timedOut)
            if case .authRequired = result {
                self.raixisStatus = .signedOut
            }
            completion(result)
        }
        if !finished && feedbackOpToken == token {
            feedbackCancel = cancel
        }
    }

    func cancelFeedbackSubmission() {
        guard feedbackSubmitting || feedbackCancel != nil else { return }
        feedbackOpToken = UUID()
        feedbackCancel?()
        feedbackCancel = nil
        feedbackSubmitting = false
    }
}
