import Foundation

/// Build edition metadata for `StarDive.app`.
///
/// Official release packages and open-source source builds are unified: every
/// build supports Raixis account sign-in as well as all open-source providers
/// (BYOK API keys, ChatGPT plan / Codex CLI, OpenAI, local Ollama, and Demo).
public enum AppEdition: String, Equatable, Sendable {
    case openSource = "opensource"
    case official = "official"

    /// Legacy `Info.plist` key retained for compatibility with older bundles.
    public static let infoPlistKey = "StarDiveEdition"

    /// Resolves the edition marker from a bundle's `Info.plist` dictionary.
    /// Defaults to `.openSource` when absent or unrecognised.
    public static func from(infoDictionary: [String: Any]?) -> AppEdition {
        guard let raw = (infoDictionary?[infoPlistKey] as? String)
                ?? (infoDictionary?["SeedDiveEdition"] as? String) else { return .openSource }
        switch raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "official", "starixs", "packaged": return .official
        default: return .openSource
        }
    }

    /// Edition of the currently running process bundle.
    public static let current: AppEdition = from(infoDictionary: Bundle.main.infoDictionary)

    /// Unified builds always expose the ChatGPT subscription ("订阅账号" / Codex CLI).
    public var supportsChatGPTPlan: Bool { true }

    /// Unified builds always expose OpenAI (GPT) planner, `OPENAI_API_KEY`, OpenAI cloud TTS, and OpenAI Realtime.
    public var supportsOpenAI: Bool { true }

    /// Unified builds always allow onboarding to detect local agent CLIs (Codex / Claude / Antigravity).
    public var supportsLocalAgentAccounts: Bool { true }

    /// All providers in `BrainLaunch.providers` are enabled in unified builds.
    public func allows(provider: BrainLaunch.Provider) -> Bool { true }

    /// All provider names are enabled in unified builds.
    public func allows(providerName: String) -> Bool { true }

    /// Fallback provider when a previous provider is unavailable.
    public var fallbackProvider: String { ModelChoice.defaultProvider }
}
