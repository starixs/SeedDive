import Foundation
import Testing
@testable import FreefallCore

@Test func raixisPayloadMapsCategoriesTagsSuggestionsAndCompactsDiagnostics() throws {
    let longLog = (1...200).map { "ERROR line-\($0): failed to locate target field in \"…\"" }.joined(separator: "\n")
    let report = """
    StarDive report (no keys, no request text, no screen content)

    App: 0.7.0
    macOS: Version 15.4
    Mode: background, capture: app
    Model: Raixis / doubao-seed-2-2-turbo, key: not-needed

    --- brain.log: 200 lines kept, 10 left out ---
    \(longLog)
    """

    let bugDraft = UserFeedback.Draft(
        kind: .bug,
        area: .input,
        title: "点击输入框未生效",
        description: "在备忘录里点击没有聚焦",
        email: "dev@example.com",
        includeDiagnostics: true,
        imagePaths: ["/tmp/repro.png"]
    )
    let ctx = UserFeedback.Context(source: .problem, prefilledTitle: "fallback")
    let built = try UserFeedback.buildRaixisPayload(
        draft: bugDraft,
        context: ctx,
        appVersion: "0.7.0",
        macOS: "15.4",
        diagnosticReport: report,
        locale: "zh"
    ).get()

    #expect(built.category == "functional")
    #expect(built.title == "点击输入框未生效")
    #expect(built.description.contains("在备忘录里点击没有聚焦"))
    #expect(built.email == "dev@example.com")
    #expect(built.page_url == "stardive://macos/0.7.0/problem")
    #expect(built.locale == "zh")
    #expect(built.images == ["/tmp/repro.png"])
    let actual = try #require(built.actual_result)
    #expect(actual.count <= UserFeedback.maxActualResultLength)
    #expect(actual.contains("App: 0.7.0"))
    #expect(actual.contains("ERROR line-200"))

    // When both current brain.log and older brain.1.log exist, compact report keeps newest brain.log traces first.
    let currentTraces = (1...25)
        .map { "agent.trace ts=2026-12-25T06:40:00Z agent=skydive sid=a1b2c3d4 turn=1 step=\($0) ev=step tier=inspect hires=ok src=2048x1280" }
        .joined(separator: "\n")
    let olderLogs = (1...60)
        .map { "ERROR old-session-line-\($0)" }
        .joined(separator: "\n")
    let multiReport = """
    StarDive report (no keys, no request text, no screen content)

    App: 0.7.0
    macOS: Version 15.4
    Mode: drive, capture: screen
    Model: Raixis / qwen3.8-omni-flash-realtime, key: not-needed

    --- brain.log: 25 lines kept, 0 left out ---
    \(currentTraces)

    --- brain.1.log: 60 lines kept, 0 left out ---
    \(olderLogs)
    """
    let compacted = UserFeedback.compactDiagnosticReport(multiReport)
    #expect(compacted.count <= UserFeedback.maxCompactReportLength)
    #expect(compacted.contains("step=25"))
    #expect(!compacted.contains("old-session-line-60"))

    // Feature request maps to "other" and auto-prefixes [建议]
    let featureDraft = UserFeedback.Draft(
        kind: .feature,
        title: "支持自定义快捷键",
        description: "希望能绑定更多触发键",
        email: "dev@example.com",
        includeDiagnostics: false
    )
    let feature = try UserFeedback.buildRaixisPayload(
        draft: featureDraft,
        context: UserFeedback.Context(source: .menuBar),
        appVersion: "0.7.0",
        macOS: "15.4",
        diagnosticReport: report,
        locale: "zh"
    ).get()
    #expect(feature.category == "other")
    #expect(feature.title == "[建议] 支持自定义快捷键")
    #expect(feature.actual_result == nil)

    // Billing maps to "billing"; experience/performance maps to "performance"
    #expect(UserFeedback.Area.raixisCategory(kind: .billing, area: .other) == "billing")
    #expect(UserFeedback.Area.raixisCategory(kind: .experience, area: .performance) == "performance")
    #expect(UserFeedback.Area.raixisCategory(kind: .experience, area: .input) == "data")
    #expect(UserFeedback.Area.raixisCategory(kind: .bug, area: .display) == "display")
}

@Test func raixisPayloadRejectsInvalidEmailEmptyFieldsAndUnsupportedImages() {
    let ctx = UserFeedback.Context(source: .settings)

    let badEmail = UserFeedback.buildRaixisPayload(
        draft: .init(title: "标题", description: "说明", email: "not-an-email"),
        context: ctx, appVersion: "0.7.0", macOS: "15.4", diagnosticReport: nil
    )
    #expect(badEmail == .failure(.invalidEmail))

    let emptyDesc = UserFeedback.buildRaixisPayload(
        draft: .init(title: "标题", description: "   ", email: "a@example.com"),
        context: ctx, appVersion: "0.7.0", macOS: "15.4", diagnosticReport: nil
    )
    #expect(emptyDesc == .failure(.emptyDescription))

    let badImg = UserFeedback.buildRaixisPayload(
        draft: .init(title: "标题", description: "说明", email: "a@example.com", imagePaths: ["/tmp/archive.zip"]),
        context: ctx, appVersion: "0.7.0", macOS: "15.4", diagnosticReport: nil
    )
    #expect(badImg == .failure(.unsupportedImage("archive.zip")))

    let tooMany = UserFeedback.buildRaixisPayload(
        draft: .init(title: "标题", description: "说明", email: "a@example.com",
                     imagePaths: (1...6).map { "/tmp/img\($0).png" }),
        context: ctx, appVersion: "0.7.0", macOS: "15.4", diagnosticReport: nil
    )
    #expect(tooMany == .failure(.tooManyImages))

    #expect(UserFeedback.validateImage(path: "/tmp/huge.png", fileSize: Int64(UserFeedback.maxImageBytes) + 1)
            == .imageTooLarge("huge.png"))
}

@Test func cliResponseParserHandlesSuccessAuthRequiredAndTimeout() {
    let ok = UserFeedback.parseCLIResponse(
        exitCode: 0,
        stdout: Data(#"{"ok":true,"id":"msg-123","message":"已收到，我们会尽快处理"}"#.utf8),
        stderr: Data(),
        timedOut: false
    )
    #expect(ok == .submitted(id: "msg-123", message: "已收到，我们会尽快处理"))

    let auth = UserFeedback.parseCLIResponse(
        exitCode: 3,
        stdout: Data(#"{"ok":false,"error":"not signed in to Raixis","status_code":401,"auth_required":true}"#.utf8),
        stderr: Data(),
        timedOut: false
    )
    #expect(auth == .authRequired("not signed in to Raixis"))

    let timedOut = UserFeedback.parseCLIResponse(exitCode: nil, stdout: Data(), stderr: Data(), timedOut: true)
    if case .failed = timedOut {
        // expected
    } else {
        Issue.record("expected .failed on timeout, got \(timedOut)")
    }
}

@Test func openSourceGitHubURLsMatchIssueTemplatesAndExcludeLogs() throws {
    #expect(UserFeedback.prefersOfficialFlow(edition: .official))
    #expect(!UserFeedback.prefersOfficialFlow(edition: .openSource))

    let bugURL = UserFeedback.GitHub.bugReportURL(
        appVersion: "0.7.0",
        osVersion: "macOS 15.4",
        mode: "background",
        provider: "Local",
        model: "qwen3-vl:4b"
    )
    let comps = try #require(URLComponents(url: bugURL, resolvingAgainstBaseURL: false))
    #expect(comps.host == "github.com")
    #expect(comps.path == "/starixs/StarDive/issues/new")
    let query = Dictionary(uniqueKeysWithValues: (comps.queryItems ?? []).map { ($0.name, $0.value ?? "") })
    #expect(query["template"] == "bug_report.yml")
    #expect(query["platform"] == "macOS")
    #expect(query["app_version"] == "0.7.0")
    #expect(query["os_version"] == "macOS 15.4")
    #expect(query["mode"] == "background / Local / qwen3-vl:4b")
    #expect(query["diagnostic_report"] == nil)

    #expect(UserFeedback.GitHub.featureRequestURL.absoluteString.contains("template=feature_request.yml"))
    #expect(UserFeedback.GitHub.securityAdvisoryURL.absoluteString == "https://github.com/starixs/StarDive/security/advisories/new")
}

@Test func weChatGroupURLAndImageBoundaryValidationEnforcesSafety() throws {
    #expect(UserFeedback.WeChatGroup.defaultRemoteURL.absoluteString
            == "https://api.raixis.com/api/feedback/stardive-wechat-qr.png")
    #expect(UserFeedback.WeChatGroup.validatedRemoteURL("https://api.raixis.com/api/feedback/stardive-wechat-qr.png")
            == URL(string: "https://api.raixis.com/api/feedback/stardive-wechat-qr.png"))
    #expect(UserFeedback.WeChatGroup.validatedRemoteURL("https://www.raixis.com/downloads/stardive/qr.png")
            == URL(string: "https://www.raixis.com/downloads/stardive/qr.png"))
    #expect(UserFeedback.WeChatGroup.validatedRemoteURL("https://cdn.starixs.com:443/stardive/wechat-qr.png")
            == URL(string: "https://cdn.starixs.com:443/stardive/wechat-qr.png"))
    #expect(UserFeedback.WeChatGroup.validatedRemoteURL("https://raixis.com/qr.png") != nil)

    let rejected = [
        "",
        "http://www.raixis.com/qr.png",
        "https://evil-raixis.com/qr.png",
        "https://raixis.com.evil.com/qr.png",
        "https://user:pass" + "@www.raixis.com/qr.png",
        "https://www.raixis.com:8443/qr.png",
        "https://evil.com%2f.raixis.com/qr.png",
        "https://.raixis.com/qr.png",
    ]
    for raw in rejected {
        #expect(UserFeedback.WeChatGroup.validatedRemoteURL(raw) == nil)
    }

    #expect(UserFeedback.WeChatGroup.resolvedRemoteURL(infoDictionary: [:]) == UserFeedback.WeChatGroup.defaultRemoteURL)
    #expect(UserFeedback.WeChatGroup.resolvedRemoteURL(infoDictionary: [UserFeedback.WeChatGroup.infoPlistURLKey: ""]) == nil)
    #expect(UserFeedback.WeChatGroup.resolvedRemoteURL(infoDictionary: [UserFeedback.WeChatGroup.infoPlistURLKey: "off"]) == nil)
    #expect(UserFeedback.WeChatGroup.resolvedRemoteURL(infoDictionary: [
        UserFeedback.WeChatGroup.infoPlistURLKey: "https://cdn.raixis.com/custom-qr.png",
    ]) == URL(string: "https://cdn.raixis.com/custom-qr.png"))
    #expect(UserFeedback.WeChatGroup.resolvedRemoteURL(infoDictionary: [
        UserFeedback.WeChatGroup.infoPlistURLKey: "https://untrusted.example/qr.png",
    ]) == UserFeedback.WeChatGroup.defaultRemoteURL)

    let pngHeader = Data([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D])
    let jpegHeader = Data([0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46, 0x49, 0x46, 0x00, 0x01])
    let webpHeader = Data([0x52, 0x49, 0x46, 0x46, 0x24, 0x00, 0x00, 0x00, 0x57, 0x45, 0x42, 0x50])
    let html404 = Data("<!doctype html><html><body>404 Not Found</body></html>".utf8)
    let oversized = pngHeader + Data(repeating: 0, count: UserFeedback.WeChatGroup.maxQRBytes)

    #expect(UserFeedback.WeChatGroup.isValidImageData(pngHeader))
    #expect(UserFeedback.WeChatGroup.isValidImageData(jpegHeader))
    #expect(UserFeedback.WeChatGroup.isValidImageData(webpHeader))
    #expect(!UserFeedback.WeChatGroup.isValidImageData(html404))
    #expect(!UserFeedback.WeChatGroup.isValidImageData(Data()))
    #expect(!UserFeedback.WeChatGroup.isValidImageData(oversized))

    let candidates = UserFeedback.WeChatGroup.bundledCandidates(
        resources: URL(fileURLWithPath: "/Applications/StarDive.app/Contents/Resources"),
        bundlePath: "/tmp/StarDive/app/build/StarDive.app"
    )
    #expect(candidates.first?.path == "/Applications/StarDive.app/Contents/Resources/StarDive/wechat-feedback-qr.png")
    #expect(candidates.last?.path.hasSuffix("/app/Resources/StarDive/wechat-feedback-qr.png") == true)

    let repoRoot = URL(fileURLWithPath: #filePath)
        .deletingLastPathComponent()
        .deletingLastPathComponent()
        .deletingLastPathComponent()
        .deletingLastPathComponent()
    let bundledAsset = repoRoot.appendingPathComponent("app/Resources/StarDive/wechat-feedback-qr.png")
    let bundledBytes = try Data(contentsOf: bundledAsset)
    #expect(UserFeedback.WeChatGroup.isValidImageData(bundledBytes))
}
