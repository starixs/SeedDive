import Foundation

/// Build edition metadata for `StarDive.app`.
///
/// User-facing StarDive builds default to `.official` (Raixis-only): users
/// register/sign in with a Raixis account and consume Raixis credits without
/// third-party API keys or other providers. Underlying multi-provider code is
/// retained in the repository for internal/library tests under `.openSource`.
public enum AppEdition: String, Equatable, Sendable {
    case openSource = "opensource"
    case official = "official"

    /// Legacy `Info.plist` key retained for compatibility with older bundles.
    public static let infoPlistKey = "StarDiveEdition"

    /// Resolves the edition marker from a bundle's `Info.plist` dictionary.
    /// Defaults to `.official` (Raixis-only) when absent or unrecognised.
    public static func from(infoDictionary: [String: Any]?) -> AppEdition {
        guard let raw = (infoDictionary?[infoPlistKey] as? String)
                ?? (infoDictionary?["SeedDiveEdition"] as? String) else { return .official }
        switch raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "opensource", "open-source", "oss": return .openSource
        default: return .official
        }
    }

    /// Edition of the currently running process bundle.
    public static let current: AppEdition = from(infoDictionary: Bundle.main.infoDictionary)

    /// Official (default) builds are Raixis-only and hide third-party subscriptions.
    public var supportsChatGPTPlan: Bool { self == .openSource }

    /// Official (default) builds are Raixis-only and hide OpenAI planner/TTS/Realtime.
    public var supportsOpenAI: Bool { self == .openSource }

    /// Official (default) builds are Raixis-only and do not probe local agent CLIs.
    public var supportsLocalAgentAccounts: Bool { self == .openSource }

    /// Official (default) builds expose only the Raixis provider.
    public func allows(provider: BrainLaunch.Provider) -> Bool {
        self == .openSource || provider.vendor == "raixis"
    }

    /// Official (default) builds expose only the Raixis provider.
    public func allows(providerName: String) -> Bool {
        self == .openSource || providerName.lowercased() == RaixisAccount.providerName.lowercased()
    }

    /// Fallback provider when a saved provider is unavailable or retired.
    public var fallbackProvider: String {
        self == .official ? RaixisAccount.providerName : ModelChoice.defaultProvider
    }
}
