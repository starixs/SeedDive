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

    // Official form with WeChat QR popover open renders cleanly in both light and dark modes,
    // as well as on the sign-in-required screen.
    for scheme in [ColorScheme.light, .dark] {
        let qrPopImg = ImageRenderer(
            content: FeedbackView(
                state: official,
                context: UserFeedback.Context(source: .problem),
                previewWeChatPopover: true
            )
            .environment(\.onboardingStatic, true)
            .environment(\.colorScheme, scheme)
        )
        #expect(qrPopImg.cgImage != nil)
    }

    let (signedOutOfficial, soStore, soSuite) = feedbackTestState(edition: .official)
    defer { soStore.removePersistentDomain(forName: soSuite) }
    signedOutOfficial.raixisStatus = .signedOut
    let signedOutImg = ImageRenderer(
        content: FeedbackView(
            state: signedOutOfficial,
            context: UserFeedback.Context(source: .settings),
            previewWeChatPopover: true
        )
        .environment(\.onboardingStatic, true)
    )
    #expect(signedOutImg.cgImage != nil)
}

private func makeSamplePNGData(size: Int = 24) throws -> Data {
    let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil,
        pixelsWide: size,
        pixelsHigh: size,
        bitsPerSample: 8,
        samplesPerPixel: 4,
        hasAlpha: true,
        isPlanar: false,
        colorSpaceName: .deviceRGB,
        bytesPerRow: 0,
        bitsPerPixel: 0
    )!
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    NSColor.black.setFill()
    NSRect(x: 0, y: 0, width: size, height: size).fill()
    NSGraphicsContext.restoreGraphicsState()
    return try #require(rep.representation(using: .png, properties: [:]))
}

@MainActor
@Test func weChatQRStoreLoadsBundledFallbackCachesRemoteAndSurvivesInvalidResponses() async throws {
    let tmp = FileManager.default.temporaryDirectory.appendingPathComponent("stardive-qr-test-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: tmp, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: tmp) }

    let bundledURL = tmp.appendingPathComponent("bundled.png")
    let cacheURL = tmp.appendingPathComponent("cache/wechat-feedback-qr.png")
    let bundledPNG = try makeSamplePNGData(size: 16)
    let remotePNG = try makeSamplePNGData(size: 32)
    try bundledPNG.write(to: bundledURL)

    // 1. Bundled fallback loads immediately; invalid remote HTML 404 never wipes bundled image or writes cache.
    let badStore = FeedbackWeChatQRStore(
        bundledURLs: [bundledURL],
        cacheURL: cacheURL,
        remoteURL: UserFeedback.WeChatGroup.defaultRemoteURL,
        fetchRemote: { _ in Data("<html>404</html>".utf8) }
    )
    badStore.loadLocalIfNeeded()
    #expect(badStore.loadState == .ready)
    #expect(badStore.image?.size.width == 16)

    await badStore.refreshNow(allowRemote: true)
    #expect(badStore.loadState == .ready)
    #expect(badStore.image?.size.width == 16)
    #expect(!FileManager.default.fileExists(atPath: cacheURL.path))

    // 2. Valid remote PNG updates in-memory image and persists to cache.
    let okStore = FeedbackWeChatQRStore(
        bundledURLs: [bundledURL],
        cacheURL: cacheURL,
        remoteURL: UserFeedback.WeChatGroup.defaultRemoteURL,
        fetchRemote: { _ in remotePNG }
    )
    await okStore.refreshNow(allowRemote: true)
    #expect(okStore.loadState == .ready)
    #expect(okStore.image?.size.width == 32)
    #expect(FileManager.default.fileExists(atPath: cacheURL.path))

    // 3. Subsequent launch reads cached remote PNG before bundled fallback with zero network.
    let offlineStore = FeedbackWeChatQRStore(
        bundledURLs: [bundledURL],
        cacheURL: cacheURL,
        remoteURL: nil,
        fetchRemote: { _ in Issue.record("unexpected remote fetch"); return nil }
    )
    await offlineStore.refreshNow(allowRemote: false)
    #expect(offlineStore.loadState == .ready)
    #expect(offlineStore.image?.size.width == 32)

    // 4. After an app upgrade ships a newer bundled QR, offline launch prefers the newer bundled image over a stale cache.
    try FileManager.default.setAttributes([.modificationDate: Date(timeIntervalSinceNow: -3600)], ofItemAtPath: cacheURL.path)
    try FileManager.default.setAttributes([.modificationDate: Date()], ofItemAtPath: bundledURL.path)
    let upgradedOfflineStore = FeedbackWeChatQRStore(
        bundledURLs: [bundledURL],
        cacheURL: cacheURL,
        remoteURL: nil,
        fetchRemote: { _ in Issue.record("unexpected remote fetch"); return nil }
    )
    await upgradedOfflineStore.refreshNow(allowRemote: false)
    #expect(upgradedOfflineStore.loadState == .ready)
    #expect(upgradedOfflineStore.image?.size.width == 16)

    // 5. With neither bundled nor remote QR available, reports honest unavailable state.
    let emptyStore = FeedbackWeChatQRStore(
        bundledURLs: [tmp.appendingPathComponent("missing.png")],
        cacheURL: tmp.appendingPathComponent("missing-cache.png"),
        remoteURL: UserFeedback.WeChatGroup.defaultRemoteURL,
        fetchRemote: { _ in nil }
    )
    await emptyStore.refreshNow(allowRemote: true)
    #expect(emptyStore.loadState == .unavailable)
    #expect(emptyStore.image == nil)
}
