import Foundation

/// Pure domain logic for dual-edition user feedback:
/// - Official builds submit directly to the Raixis backend (`POST /api/feedback/bug`) via `stardive feedback --stdin --json`.
/// - Open-source source builds route to GitHub (`starixs/StarDive` Issue templates and private security advisories) with zero remote upload.
public enum UserFeedback {
    public static let maxTitleLength = 160
    public static let maxDescriptionLength = 4000
    public static let maxActualResultLength = 2000
    public static let maxCompactReportLength = 1900
    public static let maxImages = 5
    public static let maxImageBytes = 10 * 1024 * 1024
    public static let supportedImageExtensions: Set<String> = ["png", "jpg", "jpeg", "webp"]

    /// Where the user opened feedback from.
    public enum EntrySource: String, Equatable, Sendable {
        case menuBar = "menu"
        case settings = "settings"
        case problem = "problem"
        case history = "history"

        public func pageURL(appVersion: String) -> String {
            let safeVersion = appVersion.trimmingCharacters(in: .whitespacesAndNewlines)
            let v = safeVersion.isEmpty ? "unknown" : safeVersion
            return "stardive://macos/\(v)/\(rawValue)"
        }
    }

    /// Context passed when opening the feedback window.
    public struct Context: Equatable, Sendable {
        public var source: EntrySource
        public var prefilledTitle: String
        public var prefilledProblem: String?
        public var prefilledMode: String?
        public var defaultIncludeDiagnostics: Bool

        public init(
            source: EntrySource = .menuBar,
            prefilledTitle: String = "",
            prefilledProblem: String? = nil,
            prefilledMode: String? = nil,
            defaultIncludeDiagnostics: Bool? = nil
        ) {
            self.source = source
            self.prefilledTitle = prefilledTitle
            self.prefilledProblem = prefilledProblem
            self.prefilledMode = prefilledMode
            self.defaultIncludeDiagnostics = defaultIncludeDiagnostics ?? (source == .problem)
        }
    }

    /// High-level feedback kind in the desktop UI.
    public enum Kind: String, CaseIterable, Identifiable, Equatable, Sendable {
        case bug
        case experience
        case feature
        case billing

        public var id: String { rawValue }

        public var title: String {
            switch self {
            case .bug: return tr("故障报错", "Bug")
            case .experience: return tr("效果不佳", "Quality")
            case .feature: return tr("功能建议", "Suggestion")
            case .billing: return tr("账号积分", "Account")
            }
        }
    }

    /// Desktop module selector shown for bug and quality reports.
    public enum Area: String, CaseIterable, Identifiable, Equatable, Sendable {
        case input
        case screen
        case voice
        case permissions
        case performance
        case display
        case other

        public var id: String { rawValue }

        public var title: String {
            switch self {
            case .input: return tr("点击与键盘输入", "Clicking & typing")
            case .screen: return tr("看屏与共享范围", "Screen capture & sharing")
            case .voice: return tr("语音与麦克风", "Voice & microphone")
            case .permissions: return tr("系统权限与安装", "Permissions & install")
            case .performance: return tr("响应缓慢或卡顿", "Slow or laggy")
            case .display: return tr("界面与屏幕标注", "UI & screen annotations")
            case .other: return tr("其他", "Other")
            }
        }

        /// Maps `(kind, area)` onto Raixis `BugSubmitPayload.category`.
        public static func raixisCategory(kind: Kind, area: Area) -> String {
            switch kind {
            case .bug:
                switch area {
                case .display: return "display"
                case .performance: return "performance"
                default: return "functional"
                }
            case .experience:
                switch area {
                case .performance: return "performance"
                case .display: return "display"
                default: return "data"
                }
            case .feature:
                return "other"
            case .billing:
                return "billing"
            }
        }
    }

    /// User-editable form state for Raixis submission.
    public struct Draft: Equatable, Sendable {
        public var kind: Kind
        public var area: Area
        public var title: String
        public var description: String
        public var email: String
        public var includeDiagnostics: Bool
        public var imagePaths: [String]

        public init(
            kind: Kind = .bug,
            area: Area = .input,
            title: String = "",
            description: String = "",
            email: String = "",
            includeDiagnostics: Bool = false,
            imagePaths: [String] = []
        ) {
            self.kind = kind
            self.area = area
            self.title = title
            self.description = description
            self.email = email
            self.includeDiagnostics = includeDiagnostics
            self.imagePaths = imagePaths
        }
    }

    /// JSON payload sent via stdin to `stardive feedback --stdin --json`.
    public struct RaixisPayload: Codable, Equatable, Sendable {
        public let category: String
        public let title: String
        public let description: String
        public let email: String
        public let actual_result: String?
        public let page_url: String
        public let locale: String
        public let user_agent: String
        public let images: [String]
    }

    public enum ValidationError: Equatable, Error {
        case emptyTitle
        case emptyDescription
        case invalidEmail
        case tooManyImages
        case unsupportedImage(String)
        case imageTooLarge(String)

        public var message: String {
            switch self {
            case .emptyTitle:
                return tr("请填写简短标题。", "Please enter a short title.")
            case .emptyDescription:
                return tr("请填写详细说明。", "Please describe what happened.")
            case .invalidEmail:
                return tr("请填写有效的联系邮箱。", "Please enter a valid contact email.")
            case .tooManyImages:
                return tr("最多可附带 \(maxImages) 张截图。", "You can attach up to \(maxImages) images.")
            case .unsupportedImage(let name):
                return tr("图片「\(name)」格式不支持，仅支持 PNG、JPG、WebP。", "Unsupported image format for \"\(name)\". Use PNG, JPG or WebP.")
            case .imageTooLarge(let name):
                return tr("图片「\(name)」超过 10 MB 限制。", "\"\(name)\" exceeds the 10 MB size limit.")
            }
        }
    }

    public enum SubmissionResult: Equatable, Sendable {
        case submitted(id: String, message: String)
        case authRequired(String)
        case failed(String)
    }

    /// Official builds use the direct Raixis backend form; source builds default to GitHub.
    public static func prefersOfficialFlow(edition: AppEdition) -> Bool {
        edition == .official
    }

    public static func isValidEmail(_ raw: String) -> Bool {
        let s = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !s.isEmpty, s.count <= 254, !s.contains(where: \.isWhitespace) else { return false }
        let parts = s.split(separator: "@", omittingEmptySubsequences: false)
        guard parts.count == 2, !parts[0].isEmpty, !parts[1].isEmpty else { return false }
        let domain = parts[1]
        return domain.contains(".") && !domain.hasPrefix(".") && !domain.hasSuffix(".") && !domain.contains("..")
    }

    /// Validates an image URL's extension and optional byte size before attaching.
    public static func validateImage(path: String, fileSize: Int64? = nil) -> ValidationError? {
        let url = URL(fileURLWithPath: path)
        let ext = url.pathExtension.lowercased()
        guard supportedImageExtensions.contains(ext) else {
            return .unsupportedImage(url.lastPathComponent)
        }
        if let size = fileSize, size > Int64(maxImageBytes) {
            return .imageTooLarge(url.lastPathComponent)
        }
        return nil
    }

    /// Keeps the full redacted facts header plus the newest log lines within `maxChars`
    /// so backend `actual_result` (2000-char limit) never truncates away system facts.
    /// When multiple rotated log sections exist (`brain.log` before `brain.1.log`),
    /// prioritize the newest lines of the current `brain.log` section first.
    public static func compactDiagnosticReport(_ fullReport: String, maxChars: Int = maxCompactReportLength) -> String {
        let trimmed = fullReport.trimmingCharacters(in: .whitespacesAndNewlines)
        guard trimmed.count > maxChars else { return trimmed }
        let lines = trimmed.split(separator: "\n", omittingEmptySubsequences: false).map(String.init)
        let splitIdx = lines.firstIndex { $0.hasPrefix("--- ") } ?? lines.count
        let header = lines[..<splitIdx].joined(separator: "\n")
        if header.count >= maxChars {
            return String(header.prefix(maxChars - 1)) + "…"
        }
        var sections: [[String]] = []
        for line in lines[splitIdx...] {
            if line.hasPrefix("--- ") || sections.isEmpty {
                sections.append([line])
            } else {
                sections[sections.count - 1].append(line)
            }
        }
        let notice = "\n…(older lines omitted)…\n"
        var budget = maxChars - header.count - notice.count
        var keptSections: [String] = []
        for section in sections {
            guard budget > 0 else { break }
            var tail: [String] = []
            var truncated = false
            for line in section.reversed() {
                if line.isEmpty && tail.isEmpty { continue }
                let sep = tail.isEmpty ? (keptSections.isEmpty ? 0 : 1) : 1
                let cost = line.count + sep
                guard cost <= budget else {
                    truncated = true
                    break
                }
                tail.append(line)
                budget -= cost
            }
            if !tail.isEmpty {
                keptSections.append(tail.reversed().joined(separator: "\n"))
            }
            if truncated { break }
        }
        if keptSections.isEmpty {
            return header
        }
        return header + notice + keptSections.joined(separator: "\n")
    }

    /// Builds a validated payload matching Raixis `POST /api/feedback/bug`.
    public static func buildRaixisPayload(
        draft: Draft,
        context: Context,
        appVersion: String,
        macOS: String,
        diagnosticReport: String?,
        locale: String = SeedLanguage.chinese ? "zh" : "en"
    ) -> Result<RaixisPayload, ValidationError> {
        let rawTitle = draft.title.trimmingCharacters(in: .whitespacesAndNewlines)
        let rawDesc = draft.description.trimmingCharacters(in: .whitespacesAndNewlines)
        let rawEmail = draft.email.trimmingCharacters(in: .whitespacesAndNewlines)

        guard !rawDesc.isEmpty else { return .failure(.emptyDescription) }
        guard isValidEmail(rawEmail) else { return .failure(.invalidEmail) }
        guard draft.imagePaths.count <= maxImages else { return .failure(.tooManyImages) }
        for path in draft.imagePaths {
            if let err = validateImage(path: path) { return .failure(err) }
        }

        let baseTitle: String
        if !rawTitle.isEmpty {
            baseTitle = rawTitle
        } else if !context.prefilledTitle.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            baseTitle = context.prefilledTitle.trimmingCharacters(in: .whitespacesAndNewlines)
        } else {
            return .failure(.emptyTitle)
        }

        let taggedTitle: String
        if draft.kind == .feature, !baseTitle.hasPrefix("[建议]"), !baseTitle.hasPrefix("[Feature]") {
            taggedTitle = (locale == "zh" ? "[建议] " : "[Feature] ") + baseTitle
        } else {
            taggedTitle = baseTitle
        }
        let finalTitle = String(taggedTitle.prefix(maxTitleLength))

        var descParts: [String] = []
        if draft.kind == .bug || draft.kind == .experience {
            let tag = locale == "zh" ? "【模块：\(draft.area.title)】" : "[Area: \(draft.area.title)]"
            descParts.append(tag)
        }
        descParts.append(rawDesc)
        let finalDesc = String(descParts.joined(separator: "\n").prefix(maxDescriptionLength))

        let actual: String?
        if draft.includeDiagnostics, let report = diagnosticReport, !report.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            actual = compactDiagnosticReport(report, maxChars: maxCompactReportLength)
        } else {
            actual = nil
        }

        let safeLocale = (locale == "en") ? "en" : "zh"
        let ua = String("StarDive/\(appVersion) (macOS \(macOS); official)".prefix(1000))
        return .success(
            RaixisPayload(
                category: Area.raixisCategory(kind: draft.kind, area: draft.area),
                title: finalTitle,
                description: finalDesc,
                email: rawEmail,
                actual_result: actual,
                page_url: context.source.pageURL(appVersion: appVersion),
                locale: safeLocale,
                user_agent: ua,
                images: draft.imagePaths
            )
        )
    }

    private struct RawCLIResponse: Decodable {
        let ok: Bool?
        let id: String?
        let message: String?
        let error: String?
        let status_code: Int?
        let auth_required: Bool?
    }

    /// Parses stdout/stderr from `stardive feedback --stdin --json`.
    public static func parseCLIResponse(exitCode: Int32?, stdout: Data, stderr: Data, timedOut: Bool) -> SubmissionResult {
        if timedOut {
            return .failed(tr("提交反馈超时，请检查网络后重试。", "Submitting feedback timed out. Check your network and try again."))
        }
        if !stdout.isEmpty, let raw = try? JSONDecoder().decode(RawCLIResponse.self, from: stdout) {
            if raw.ok == true, let id = raw.id?.trimmingCharacters(in: .whitespacesAndNewlines), !id.isEmpty {
                let msg = raw.message?.trimmingCharacters(in: .whitespacesAndNewlines)
                return .submitted(id: id, message: (msg?.isEmpty == false ? msg! : tr("已收到，我们会尽快处理。", "Received. We will follow up soon.")))
            }
            let err = raw.error.map { BrainLaunch.redact($0, secrets: []) }
                ?? tr("提交失败，请稍后重试。", "Submission failed. Please try again.")
            if raw.auth_required == true || raw.status_code == 401 || RaixisAccount.isNotSignedInError(err) {
                return .authRequired(err)
            }
            return .failed(err)
        }
        let fallback = RaixisAccount.parseError(stdout) ?? RaixisAccount.parseError(stderr)
        if RaixisAccount.isNotSignedInError(fallback) {
            return .authRequired(fallback ?? tr("请先登录锐识账号。", "Please sign in with Raixis first."))
        }
        if exitCode == 0 {
            return .failed(tr("提交响应格式异常，请稍后重试。", "Unexpected response format. Please try again."))
        }
        return .failed(fallback ?? tr("无法提交反馈，请稍后重试。", "Could not submit feedback. Please try again."))
    }

    /// GitHub links for open-source builds (aligned with `.github/ISSUE_TEMPLATE/*.yml`).
    public enum GitHub {
        public static let repoBase = "https://github.com/starixs/StarDive"
        public static let securityAdvisoryURL = URL(string: "\(repoBase)/security/advisories/new")!
        public static let featureRequestURL = URL(string: "\(repoBase)/issues/new?template=feature_request.yml&platform=macOS")!

        /// Builds a prefilled GitHub Bug Issue URL matching `bug_report.yml` field IDs.
        /// Never puts logs, request text, or secrets in query parameters.
        public static func bugReportURL(
            appVersion: String,
            osVersion: String,
            mode: String,
            provider: String? = nil,
            model: String? = nil
        ) -> URL {
            var components = URLComponents(string: "\(repoBase)/issues/new")!
            let modeSummary: String = {
                let parts = [mode, provider, model]
                    .compactMap { $0?.trimmingCharacters(in: .whitespacesAndNewlines) }
                    .filter { !$0.isEmpty }
                return String(parts.joined(separator: " / ").prefix(120))
            }()
            var items: [URLQueryItem] = [
                URLQueryItem(name: "template", value: "bug_report.yml"),
                URLQueryItem(name: "edition", value: "开源自编译 / Open-source build"),
                URLQueryItem(name: "platform", value: "macOS"),
                URLQueryItem(name: "app_version", value: String(appVersion.prefix(64))),
            ]
            let cleanOS = osVersion.trimmingCharacters(in: .whitespacesAndNewlines)
            if !cleanOS.isEmpty {
                items.append(URLQueryItem(name: "os_version", value: String(cleanOS.prefix(80))))
            }
            if !modeSummary.isEmpty {
                items.append(URLQueryItem(name: "mode", value: modeSummary))
            }
            components.queryItems = items
            return components.url ?? URL(string: "\(repoBase)/issues/new?template=bug_report.yml")!
        }
    }

    /// Bundled fallback lookup, cache path, and boundary validation for the
    /// official WeChat feedback group QR popover.
    public enum WeChatGroup {
        public static let resourceSubdirectory = "StarDive"
        public static let bundledFilename = "wechat-feedback-qr.png"
        public static let infoPlistURLKey = "StarDiveFeedbackWeChatQRURL"
        public static let defaultRemoteURL = URL(string: "https://api.raixis.com/api/feedback/stardive-wechat-qr.png")!
        public static let previewSamplePayload = "https://www.starixs.com/downloads/stardive"
        public static let maxQRBytes = 2 * 1024 * 1024

        /// Only allow `https://` URLs on `raixis.com`, `starixs.com`, or their subdomains
        /// on port 443, rejecting credentials, percent-encoded hosts, and invalid DNS labels.
        public static func validatedRemoteURL(_ raw: String?) -> URL? {
            guard let trimmed = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty,
                  let components = URLComponents(string: trimmed),
                  components.scheme?.lowercased() == "https",
                  components.user == nil, components.password == nil,
                  components.port == nil || components.port == 443,
                  let rawHost = components.host, !rawHost.isEmpty,
                  let encodedHost = components.percentEncodedHost,
                  encodedHost == rawHost,
                  !encodedHost.contains("%")
            else { return nil }
            let stripped = rawHost.hasSuffix(".") ? String(rawHost.dropLast()) : rawHost
            guard !stripped.isEmpty, !stripped.hasPrefix("."), !stripped.contains("..") else { return nil }
            let host = stripped.lowercased()
            let labels = host.split(separator: ".", omittingEmptySubsequences: false)
            let validLabels = !labels.isEmpty && labels.allSatisfy { label in
                guard !label.isEmpty, !label.hasPrefix("-"), !label.hasSuffix("-") else { return false }
                return label.unicodeScalars.allSatisfy { s in
                    (s.value >= 0x61 && s.value <= 0x7A)
                        || (s.value >= 0x30 && s.value <= 0x39)
                        || s.value == 0x2D
                }
            }
            let allowedHost = host == "raixis.com" || host.hasSuffix(".raixis.com")
                || host == "starixs.com" || host.hasSuffix(".starixs.com")
            guard validLabels, allowedHost else { return nil }
            return components.url
        }

        /// Resolves the remote QR URL from Info.plist override if valid, otherwise `defaultRemoteURL`.
        /// An explicit empty string or `"off"` in Info.plist disables remote refresh.
        public static func resolvedRemoteURL(infoDictionary: [String: Any]? = Bundle.main.infoDictionary) -> URL? {
            if let raw = infoDictionary?[infoPlistURLKey] as? String {
                let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
                if trimmed.isEmpty || trimmed.caseInsensitiveCompare("off") == .orderedSame {
                    return nil
                }
                return validatedRemoteURL(trimmed) ?? defaultRemoteURL
            }
            return defaultRemoteURL
        }

        /// Bundled QR lookup order: `.app/Contents/Resources/StarDive/` first,
        /// then the development checkout's `app/Resources/StarDive/`.
        public static func bundledCandidates(resources: URL?, bundlePath: String) -> [URL] {
            var out: [URL] = []
            if let resources {
                out.append(resources.appendingPathComponent(resourceSubdirectory).appendingPathComponent(bundledFilename))
            }
            let root = BrainLaunch.rootNextTo(bundlePath: bundlePath)
            out.append(
                URL(fileURLWithPath: root)
                    .appendingPathComponent("app/Resources")
                    .appendingPathComponent(resourceSubdirectory)
                    .appendingPathComponent(bundledFilename)
            )
            return out
        }

        /// Cache location for the latest verified remote QR image.
        public static func cacheFileURL(cachesDirectory: URL) -> URL {
            cachesDirectory
                .appendingPathComponent("StarDive", isDirectory: true)
                .appendingPathComponent(bundledFilename)
        }

        /// Validates image bytes at the process/network boundary: non-empty, within `maxQRBytes`,
        /// and matching PNG, JPEG, or WebP magic headers so HTML error pages never overwrite cache.
        public static func isValidImageData(_ data: Data) -> Bool {
            guard data.count >= 12, data.count <= maxQRBytes else { return false }
            let bytes = [UInt8](data.prefix(12))
            if bytes.starts(with: [0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]) {
                return true
            }
            if bytes.starts(with: [0xFF, 0xD8, 0xFF]) {
                return true
            }
            if bytes[0] == 0x52, bytes[1] == 0x49, bytes[2] == 0x46, bytes[3] == 0x46,
               bytes[8] == 0x57, bytes[9] == 0x45, bytes[10] == 0x42, bytes[11] == 0x50 {
                return true
            }
            return false
        }
    }
}
