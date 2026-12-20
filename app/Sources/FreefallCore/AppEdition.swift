import Foundation

/// Distinguishes open-source source builds from official Starixs release packages.
///
/// Open-source builds default to `.openSource` and keep every upstream capability
/// (including the ChatGPT plan / Codex CLI, OpenAI provider and speech options, and
/// local third-party CLI detection). Official release packaging stamps
/// `StarDiveEdition = official` into the signed `StarDive.app/Contents/Info.plist`,
/// which disables ChatGPT/OpenAI entries and third-party CLI probing while keeping
/// the underlying source code intact for open-source contributors.
public enum AppEdition: String, Equatable, Sendable {
    case openSource = "opensource"
    case official = "official"

    /// Key written into `StarDive.app/Contents/Info.plist` when packaging an official build.
    public static let infoPlistKey = "StarDiveEdition"

    /// Resolves the edition from a bundle's `Info.plist` dictionary.
    /// Defaults to `.openSource` when absent or unrecognised.
    public static func from(infoDictionary: [String: Any]?) -> AppEdition {
        guard let raw = (infoDictionary?[infoPlistKey] as? String)
                ?? (infoDictionary?["SeedDiveEdition"] as? String) else { return .openSource }
        switch raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "official", "starixs", "packaged": return .official
        default: return .openSource
        }
    }

    /// Edition of the currently running process bundle. Source builds and tests default to `.openSource`.
    public static let current: AppEdition = from(infoDictionary: Bundle.main.infoDictionary)

    /// Whether the ChatGPT subscription ("订阅账号" / Codex CLI) is exposed or probed.
    public var supportsChatGPTPlan: Bool { self == .openSource }

    /// Whether OpenAI (GPT) planner, `OPENAI_API_KEY`, OpenAI cloud TTS, and OpenAI Realtime are exposed.
    public var supportsOpenAI: Bool { self == .openSource }

    /// Whether onboarding scans for third-party local agent CLIs (Codex / Claude / Antigravity).
    public var supportsLocalAgentAccounts: Bool { self == .openSource }

    /// Whether a provider in `BrainLaunch.providers` is enabled in this edition.
    public func allows(provider: BrainLaunch.Provider) -> Bool {
        if !supportsChatGPTPlan && (provider.vendor == "chatgpt" || provider.name == ChatGPTPlan.providerName) {
            return false
        }
        if !supportsOpenAI && (provider.vendor == "openai" || provider.name == "OpenAI") {
            return false
        }
        return true
    }

    /// Whether a provider name (case-insensitive) is enabled in this edition.
    public func allows(providerName: String) -> Bool {
        let lower = providerName.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if !supportsChatGPTPlan && (lower == ChatGPTPlan.providerName.lowercased() || lower == "chatgpt" || lower == "codex") {
            return false
        }
        if !supportsOpenAI && lower == "openai" {
            return false
        }
        return true
    }

    /// Fallback provider when a stored or requested provider is unavailable in this edition.
    public var fallbackProvider: String {
        self == .official ? Doubao.name : ModelChoice.defaultProvider
    }
}
