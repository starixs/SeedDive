import Foundation

/// Build edition metadata for `StarDive.app`.
///
/// Self-built applications can use saved keys and local models. Official
/// releases are explicitly marked and use Raixis account sign-in only.
public enum AppEdition: String, Equatable, Sendable {
    case openSource = "opensource"
    case official = "official"

    /// Edition written to `Info.plist` by the packaging scripts.
    public static let infoPlistKey = "StarDiveEdition"

    /// Resolves the edition marker from a bundle's `Info.plist` dictionary.
    /// SwiftPM builds have no marker. An explicit but invalid marker stays restricted.
    public static func from(infoDictionary: [String: Any]?) -> AppEdition {
        guard let marker = infoDictionary?[infoPlistKey] ?? infoDictionary?["SeedDiveEdition"] else { return .openSource }
        guard let raw = marker as? String else { return .official }
        switch raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "opensource", "open-source", "oss": return .openSource
        default: return .official
        }
    }

    /// Edition of the currently running process bundle.
    public static let current: AppEdition = from(infoDictionary: Bundle.main.infoDictionary)

    /// Official builds are Raixis-only and hide third-party subscriptions.
    public var supportsChatGPTPlan: Bool { self == .openSource }

    /// Official builds are Raixis-only and hide OpenAI planner/TTS/Realtime.
    public var supportsOpenAI: Bool { self == .openSource }

    /// Official builds are Raixis-only and do not probe local agent CLIs.
    public var supportsLocalAgentAccounts: Bool { self == .openSource }

    /// Official builds expose only the Raixis provider.
    public func allows(provider: BrainLaunch.Provider) -> Bool {
        self == .openSource || provider.vendor == "raixis"
    }

    /// Official builds expose only the Raixis provider.
    public func allows(providerName: String) -> Bool {
        self == .openSource || providerName.lowercased() == RaixisAccount.providerName.lowercased()
    }

    /// Fallback provider when a saved provider is unavailable or retired.
    public var fallbackProvider: String {
        self == .official ? RaixisAccount.providerName : ModelChoice.defaultProvider
    }
}
