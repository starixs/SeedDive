import AppKit
import Foundation
@testable import FreefallClient
@testable import FreefallCore
import SwiftUI
import Testing
@testable import FreefallApp

@MainActor
private func feedbackTestState(edition: AppEdition) -> (AppState, UserDefaults, String) {
    let suite = "com.starixs.StarDive.feedback-tests.\(UUID().uuidString)"
    let store = UserDefaults(suiteName: suite)!
    store.removePersistentDomain(forName: suite)
    let state = AppState(store: store, edition: edition)
    state.keyIsSaved = { _ in false }
    state.applyBrainSettings = {}
    return (state, store, suite)
}

@MainActor
@Test func officialFeedbackSubmitsJSONOverStdinAndHandlesCancelAndAuthExpiry() throws {
    let (state, store, suite) = feedbackTestState(edition: .official)
    defer { store.removePersistentDomain(forName: suite) }
    state.raixisStatus = .signedIn(.init(email: "demo@example.com", displayName: "Demo", credits: 42))

    var capturedArgs: [String] = []
    var capturedStdin = Data()
    var finish: ((Int32?, Data, Data, Bool) -> Void)?
    state.runRaixisFeedbackCLI = { args, stdin, _, done in
        capturedArgs = args
        capturedStdin = stdin
        finish = done
        return {}
    }

    var outcome: UserFeedback.SubmissionResult?
    let draft = UserFeedback.Draft(
        kind: .bug,
        area: .voice,
        title: "语音收音中断",
        description: "连续语音停顿后未继续收音",
        email: "demo@example.com",
        includeDiagnostics: true
    )
    let ctx = UserFeedback.Context(source: .problem, prefilledTitle: "桌面任务遇到问题")
    state.submitFeedback(draft: draft, context: ctx) { outcome = $0 }

    #expect(state.feedbackSubmitting)
    #expect(capturedArgs == ["feedback", "--stdin", "--json"])
    let decoded = try JSONDecoder().decode(UserFeedback.RaixisPayload.self, from: capturedStdin)
    #expect(decoded.category == "functional")
    #expect(decoded.title == "语音收音中断")
    #expect(decoded.email == "demo@example.com")
    #expect(decoded.page_url.hasSuffix("/problem"))
    #expect(decoded.actual_result?.contains("StarDive report") == true)

    finish?(0, Data(#"{"ok":true,"id":"fb-9001","message":"已收到，我们会尽快处理"}"#.utf8), Data(), false)
    #expect(!state.feedbackSubmitting)
    #expect(outcome == .submitted(id: "fb-9001", message: "已收到，我们会尽快处理"))

    // 401 resets raixisStatus to .signedOut
    state.submitFeedback(draft: draft, context: ctx) { outcome = $0 }
    finish?(3, Data(#"{"ok":false,"error":"session expired","status_code":401,"auth_required":true}"#.utf8), Data(), false)
    #expect(outcome == .authRequired("session expired"))
    #expect(state.raixisStatus == .signedOut)

    // Cancel ignores late callbacks
    var cancelled = false
    var lateDone: ((Int32?, Data, Data, Bool) -> Void)?
    state.runRaixisFeedbackCLI = { _, _, _, done in
        lateDone = done
        return { cancelled = true }
    }
    var lateOutcome: UserFeedback.SubmissionResult?
    state.submitFeedback(draft: draft, context: ctx) { lateOutcome = $0 }
    state.cancelFeedbackSubmission()
    #expect(cancelled && !state.feedbackSubmitting)
    lateDone?(0, Data(#"{"ok":true,"id":"stale"}"#.utf8), Data(), false)
    #expect(lateOutcome == nil)
}

private final class FeedbackPasteboard: PasteboardWriting {
    var text: String?
    func write(_ text: String) -> Bool {
        self.text = text
        return true
    }
}

@MainActor
@Test func openSourceBugReportCopiesRedactedDiagnosticsAndOpensGitHubWithoutRaixisCLI() {
    let (state, store, suite) = feedbackTestState(edition: .openSource)
    defer { store.removePersistentDomain(forName: suite) }

    let board = FeedbackPasteboard()
    state.pasteboard = board
    var openedURL: URL?
    state.openExternalURL = { openedURL = $0; return true }
    var cliCalled = false
    state.runRaixisFeedbackCLI = { _, _, _, _ in
        cliCalled = true
        return {}
    }

    let result = state.openGitHubBugReport(context: UserFeedback.Context(source: .settings))
    #expect(result.copied && result.opened)
    #expect(!cliCalled)
    #expect(board.text?.contains("StarDive report (no keys, no request text, no screen content)") == true)
    #expect(openedURL?.absoluteString.contains("https://github.com/starixs/StarDive/issues/new") == true)
    #expect(openedURL?.absoluteString.contains("template=bug_report.yml") == true)
}

@MainActor
@Test func feedbackAndEntryViewsRenderForBothEditions() {
    _ = NSApplication.shared

    let (official, officialStore, officialSuite) = feedbackTestState(edition: .official)
    defer { officialStore.removePersistentDomain(forName: officialSuite) }
    official.raixisStatus = .signedIn(.init(email: "demo@example.com", displayName: "Demo", credits: 88))
    let offImg = ImageRenderer(
        content: FeedbackView(state: official, context: UserFeedback.Context(source: .problem))
            .environment(\.onboardingStatic, true)
    )
    #expect(offImg.cgImage != nil)

    let (oss, ossStore, ossSuite) = feedbackTestState(edition: .openSource)
    defer { ossStore.removePersistentDomain(forName: ossSuite) }
    oss.raixisStatus = .signedOut
    let ossImg = ImageRenderer(
        content: FeedbackView(state: oss, context: UserFeedback.Context(source: .menuBar))
            .environment(\.onboardingStatic, true)
    )
    #expect(ossImg.cgImage != nil)

    let settingsAbout = ImageRenderer(
        content: SettingsView(state: oss).about.frame(width: 600).environment(\.onboardingStatic, true)
    )
    #expect(settingsAbout.cgImage != nil)
}
