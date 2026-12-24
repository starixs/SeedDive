import Foundation

/// Pure logic and data types for Raixis account authentication (`raixis:*` provider).
/// Raixis is optional for source builds and required for official releases.
public enum RaixisAccount {
    public static let providerName = "Raixis"
    public static let testGateway = Bundle.main.object(forInfoDictionaryKey: "StarDiveTestGateway") as? Bool == true
    public static let jevPreference = testGateway ? "raixisTestJevAvailable" : "raixisJevAvailable"
    public static let defaultModel = "doubao-seed-2-2-turbo"
    public static let rechargeURL = URL(string: "https://www.raixis.com/recharge?tab=credits&from=stardive")!

    /// Compatibility for callers checking the running bundle.
    public static let officialRaixisOnly = isRaixisOnly()

    /// True when `edition` restricts the UI strictly to Raixis account sign-in.
    public static func isRaixisOnly(edition: AppEdition = .current) -> Bool {
        edition == .official
    }

    public struct Profile: Equatable, Sendable {
        public let email: String
        public let displayName: String
        public let credits: Int
        public let creditDebt: Int
        public let rechargeURL: URL
        public let jevAvailable: Bool
        public let realtimeAvailable: Bool
        public let skydiveAvailable: Bool

        public init(email: String, displayName: String, credits: Int, creditDebt: Int = 0,
                    rechargeURL: URL = RaixisAccount.rechargeURL, jevAvailable: Bool = false,
                    realtimeAvailable: Bool = false, skydiveAvailable: Bool = false) {
            self.email = email
            self.displayName = displayName
            self.credits = credits
            self.creditDebt = creditDebt
            self.rechargeURL = rechargeURL
            self.jevAvailable = jevAvailable
            self.realtimeAvailable = realtimeAvailable
            self.skydiveAvailable = skydiveAvailable
        }

        public var label: String {
            let name = displayName.trimmingCharacters(in: .whitespacesAndNewlines)
            if !name.isEmpty { return name }
            let mail = email.trimmingCharacters(in: .whitespacesAndNewlines)
            if !mail.isEmpty { return mail }
            return RaixisAccount.providerName
        }

        private struct IntLike: Decodable {
            let value: Int
            init(from decoder: Decoder) throws {
                let c = try decoder.singleValueContainer()
                if let i = try? c.decode(Int.self) {
                    value = i
                } else if let d = try? c.decode(Double.self), d.isFinite,
                          let exact = Int(exactly: d.rounded(.towardZero)) {
                    value = exact
                } else {
                    throw DecodingError.typeMismatch(Int.self, .init(codingPath: decoder.codingPath, debugDescription: "expected integer-representable number"))
                }
            }
        }

        // Optional capability fields can be malformed without invalidating a login.
        private struct Capability<T: Decodable>: Decodable {
            let value: T?
            init(from decoder: Decoder) { value = try? T(from: decoder) }
        }

        private struct RawProfile: Decodable {
            let ok: Bool?
            let authenticated: Bool?
            let logged_in: Bool?
            let email: String?
            let display_name: String?
            let credits: IntLike?
            let credit_debt: IntLike?
            let recharge_url: String?
            let jev_available: Bool?
            let realtime_available: Capability<Bool>?
            let realtime_models: Capability<[String]>?
        }

        /// Parse JSON printed by `stardive whoami --json` or `stardive login --json`.
        /// Requires `ok == true` and (`authenticated == true` or `logged_in == true`).
        public static func parse(_ data: Data) -> Profile? {
            guard !data.isEmpty,
                  let raw = try? JSONDecoder().decode(RawProfile.self, from: data),
                  raw.ok == true,
                  raw.authenticated == true || raw.logged_in == true
            else { return nil }
            let email = (raw.email ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let displayName = (raw.display_name ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            let credits = raw.credits?.value ?? 0
            let creditDebt = raw.credit_debt?.value ?? 0
            let url = RaixisAccount.validatedRechargeURL(raw.recharge_url)
            return Profile(email: email, displayName: displayName, credits: credits, creditDebt: creditDebt, rechargeURL: url,
                           jevAvailable: raw.jev_available == true, realtimeAvailable: raw.realtime_available?.value == true,
                           skydiveAvailable: raw.realtime_models?.value?.contains(LiveProviders.skydiveModel) == true)
        }
    }

    public enum Status: Equatable, Sendable {
        case unchecked
        case signedOut
        case signingIn
        case signedIn(Profile)
        case failed(String)

        public var realtimeProvider: String? {
            guard case .signedIn(let profile) = self else { return nil }
            if profile.skydiveAvailable { return LiveProviders.raixisSkydive }
            return profile.realtimeAvailable ? LiveProviders.raixisRealtime : nil
        }

        public var isSignedIn: Bool {
            if case .signedIn = self { return true }
            return false
        }
    }

    /// Only allow `https://` URLs on `raixis.com` or `*.raixis.com` without embedded credentials,
    /// percent-encoded host characters, invalid DNS labels, or non-443 ports.
    public static func validatedRechargeURL(_ raw: String?) -> URL {
        guard let trimmed = raw?.trimmingCharacters(in: .whitespacesAndNewlines), !trimmed.isEmpty,
              let components = URLComponents(string: trimmed),
              components.scheme?.lowercased() == "https",
              components.user == nil, components.password == nil,
              components.port == nil || components.port == 443,
              let rawHost = components.host, !rawHost.isEmpty,
              let encodedHost = components.percentEncodedHost,
              encodedHost == rawHost,
              !encodedHost.contains("%")
        else { return rechargeURL }
        let stripped = rawHost.hasSuffix(".") ? String(rawHost.dropLast()) : rawHost
        guard !stripped.isEmpty, !stripped.hasPrefix("."), !stripped.contains("..") else { return rechargeURL }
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
        guard validLabels,
              host == "raixis.com" || host.hasSuffix(".raixis.com"),
              let url = components.url
        else { return rechargeURL }
        return url
    }

    private struct RawLogout: Decodable {
        let ok: Bool?
        let logged_out: Bool?
    }

    /// True when `stardive logout --json` reported a completed local sign-out.
    public static func parseLogoutSucceeded(_ data: Data) -> Bool {
        guard !data.isEmpty,
              let raw = try? JSONDecoder().decode(RawLogout.self, from: data)
        else { return false }
        return raw.ok == true && raw.logged_out == true
    }

    /// Clean subprocess environment for `stardive login/whoami/logout --json`:
    /// symmetric with `BrainLaunch.childEnvironment` for `raixis:` so UI account
    /// status and the launched brain always read the same Keychain session and
    /// default API endpoint (never overridden by shell `RAIXIS_ACCESS_TOKEN`,
    /// `STARDIVE_RAIXIS_*`, `SEEDDIVE_RAIXIS_*`, or inherited API keys).
    public static func cliEnvironment(base: [String: String]) -> [String: String] {
        var env = BrainLaunch.childEnvironment(
            base: base,
            keys: [:],
            providerSpec: BrainLaunch.spec(provider: providerName, model: defaultModel)
        )
        env.removeValue(forKey: "FREEFALL_EXIT_WITH_APP")
        env.removeValue(forKey: "FREEFALL_APP_KEYS")
        return env
    }

    private struct RawError: Decodable {
        let error: String?
    }

    /// Extract a redacted, human-readable error message from failed CLI JSON or plain output.
    public static func parseError(_ data: Data) -> String? {
        guard !data.isEmpty else { return nil }
        if let raw = try? JSONDecoder().decode(RawError.self, from: data),
           let msg = raw.error?.trimmingCharacters(in: .whitespacesAndNewlines), !msg.isEmpty {
            return BrainLaunch.redact(msg, secrets: [])
        }
        let text = String(decoding: data, as: UTF8.self)
        let lines = text.split(whereSeparator: \.isNewline)
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        guard let last = lines.last else { return nil }
        return BrainLaunch.redact(String(last.prefix(240)), secrets: [])
    }

    /// True when a `whoami` error indicates there is no active Raixis sign-in yet.
    public static func isNotSignedInError(_ message: String?) -> Bool {
        guard let lower = message?.lowercased() else { return false }
        return lower.contains("not signed in") || lower.contains("signed out") || lower.contains("session expired")
    }

    /// Providers shown in the app UI: Raixis only in official builds; optional and listed last in source builds.
    public static func visibleProviders(edition: AppEdition = .current) -> [BrainLaunch.Provider] {
        let raixis = BrainLaunch.provider(named: providerName, edition: edition)
        if isRaixisOnly(edition: edition) { return [raixis] }
        return BrainLaunch.providers(for: edition).filter { $0.name != providerName } + [raixis]
    }

    /// Open-source providers (empty in Raixis-only official builds).
    public static func openSourceProviders(edition: AppEdition = .current) -> [BrainLaunch.Provider] {
        if isRaixisOnly(edition: edition) { return [] }
        return BrainLaunch.providers(for: edition).filter { $0.name != providerName }
    }
}
