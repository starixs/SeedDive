import Foundation

/// Checks a pasted API key before it is saved to the Keychain: one free
/// request that lists models or describes the key. No screenshot, no prompt,
/// nothing billed. The request goes where the brain will send that key: the
/// company's own API, or the base URL the user set for it (a gateway or a
/// proxy, `FREEFALL_<VENDOR>_BASE_URL` or `[base_urls]` in the brain's
/// config). A base URL the brain itself would refuse never gets the key; the
/// key is then saved without a check and shown as not verified, so a gateway
/// user can always finish setup.
public enum KeyCheck {
    public enum Verdict: Equatable, Sendable {
        /// The company (or the gateway) accepted the key.
        case valid
        /// The company accepted the key but is limiting it (quota or rate).
        case limited
        /// The company refused the key.
        case refused
        /// No answer we can trust (offline, a server error): the user decides.
        case unreachable
        /// Saved without a check: a custom base URL that was not checked, or
        /// a gateway that gave no usable answer.
        case notVerified

        /// Whether to save without asking again.
        public var saves: Bool { self == .valid || self == .limited || self == .notVerified }

        public var message: String {
            switch self {
            case .valid: return tr("密钥验证成功，已保存至钥匙串。", "Key checked and saved in the Keychain.")
            case .limited: return tr("密钥已保存，服务商提示调用受限或额度不足。", "Key accepted and saved, but the company says it is over its limit or out of credit.")
            case .refused: return tr("密钥被拒绝，请核对地域和密钥。", "The company refused this key. Check it and paste it again.")
            case .unreachable: return tr("暂时无法验证，可检查网络后重试或直接保存。", "Could not check the key (no connection?). Save it anyway, or try again.")
            case .notVerified: return tr("已保存，尚未验证密钥。", "Saved in the Keychain, not verified: your custom base URL could not confirm the key.")
            }
        }
    }

    /// Raw HTTP response returned by a key check or model discovery request.
    public struct HTTPResult: Equatable, Sendable {
        public let status: Int?
        public let body: Data

        public init(status: Int?, body: Data = Data()) {
            self.status = status
            self.body = body
        }
    }

    /// Combined result of checking an API key and reading available models from the same endpoint.
    public struct Inspection: Equatable, Sendable {
        public let verdict: Verdict
        public let models: [DiscoveredModel]
        public let recommendedModel: String?

        public init(verdict: Verdict, models: [DiscoveredModel] = [], recommendedModel: String? = nil) {
            self.verdict = verdict
            self.models = models
            self.recommendedModel = recommendedModel
        }
    }

    /// The brain's vendor and default base URL for a provider (src/freefall/config.py
    /// DEFAULT_BASE_URLS), the check's path under it, an optional separate models
    /// catalog path (OpenRouter validates keys on `/key` and lists models on `/models`),
    /// and the key's header.
    struct Route {
        let vendor: String
        let base: String
        let path: String
        let modelsPath: String?
        let headers: (String) -> [String: String]

        init(vendor: String, base: String, path: String, modelsPath: String? = nil,
             headers: @escaping (String) -> [String: String]) {
            self.vendor = vendor
            self.base = base
            self.path = path
            self.modelsPath = modelsPath
            self.headers = headers
        }
    }

    static func route(_ provider: String) -> Route? {
        let bearer: (String) -> [String: String] = { ["Authorization": "Bearer \($0)"] }
        switch provider {
        case "OpenAI": return Route(vendor: "openai", base: "https://api.openai.com/v1", path: "/models", headers: bearer)
        case "Anthropic":
            return Route(vendor: "anthropic", base: "https://api.anthropic.com/v1", path: "/models",
                         headers: { ["x-api-key": $0, "anthropic-version": "2023-06-01"] })
        case "Gemini":
            return Route(vendor: "gemini", base: "https://generativelanguage.googleapis.com/v1beta", path: "/models",
                         headers: { ["x-goog-api-key": $0] })
        case "OpenRouter":
            return Route(vendor: "openrouter", base: "https://openrouter.ai/api/v1", path: "/key",
                         modelsPath: "/models", headers: bearer)
        case "Qwen (China)": return Route(vendor: "bailian", base: "https://maas.qianwenaiapi.com/compatible-mode/v1", path: "/models", headers: bearer)
        case "Doubao": return Route(vendor: "ark", base: "https://ark.cn-beijing.volces.com/api/v3", path: "/models", headers: bearer)
        case "DeepSeek": return Route(vendor: "deepseek", base: "https://api.deepseek.com", path: "/models", headers: bearer)
        case OpenAICompatible.name: return Route(vendor: OpenAICompatible.vendor, base: "", path: "/models", headers: bearer)
        default: return nil
        }
    }

    /// The provider's built-in API base URL, or nil for custom endpoints without a fixed host.
    public static func defaultBaseURL(provider: String) -> String? {
        if provider == "Local" { return "http://127.0.0.1:11434/v1" }
        guard let base = route(provider)?.base, !base.isEmpty else { return nil }
        return base
    }

    private static func normalizedCheckBase(_ raw: String?) -> String {
        var trimmed = raw?.trimmingCharacters(in: .whitespacesAndNewlines)
            .trimmingCharacters(in: CharacterSet(charactersIn: "/")) ?? ""
        if trimmed.lowercased().hasSuffix("/chat/completions") {
            trimmed = String(trimmed.dropLast("/chat/completions".count))
                .trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        }
        return trimmed
    }

    /// Maps a Keychain account name (e.g. `OPENAI_API_KEY`) back to the provider
    /// that can verify it, nil for auxiliary keys without a model check route.
    public static func provider(forKeyAccount account: String, edition: AppEdition = .openSource) -> BrainLaunch.Provider? {
        BrainLaunch.providers(for: edition).first { $0.keyAccount == account && route($0.name) != nil }
    }

    /// The brain's vendor name for a provider (`openai`, `anthropic` ...), nil without a key check.
    public static func vendor(provider: String) -> String? { route(provider)?.vendor }

    /// Would the brain send keys to this base URL? The same rule as
    /// `check_base_url` in src/freefall/config.py: http or https with a
    /// host, no credentials in the URL, and cleartext http only to this Mac
    /// (or with FREEFALL_ALLOW_CLEARTEXT_BASE_URL=1).
    public static func brainAllows(baseURL: String, allowCleartext: Bool = false) -> Bool {
        guard let c = URLComponents(string: baseURL), let scheme = c.scheme?.lowercased(),
              let host = c.host, !host.isEmpty, c.user == nil, c.password == nil,
              !(c.percentEncodedHost ?? "").contains("@") else { return false }
        switch scheme {
        case "https": return true
        case "http": return allowCleartext || Disclosure.isLoopback(host: host.hasSuffix(".") ? String(host.dropLast()) : host)
        default: return false
        }
    }

    /// What a check does for this provider and base URL.
    public enum Plan: Equatable {
        /// Send this request (to the company, or to an allowed custom base URL).
        case send(URLRequest, custom: Bool)
        /// Save without sending the key anywhere: a custom base URL the brain would refuse.
        case saveUnchecked
        /// Nothing to check (no key, or a provider without a key).
        case none
    }

    /// `baseURL`: the custom base URL the brain will use for this provider,
    /// nil or empty for the company's own API.
    public static func plan(provider: String, key: String, baseURL: String? = nil,
                            allowCleartext: Bool = false) -> Plan {
        let k = key.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !k.isEmpty, let r = route(provider) else { return .none }
        let custom = normalizedCheckBase(baseURL)
        if r.base.isEmpty {
            guard !custom.isEmpty, brainAllows(baseURL: custom, allowCleartext: allowCleartext),
                  let url = URL(string: custom + r.path) else { return .saveUnchecked }
            var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 10)
            req.httpMethod = "GET"
            for (h, v) in r.headers(k) { req.setValue(v, forHTTPHeaderField: h) }
            return .send(req, custom: true)
        }
        let isCustom = !custom.isEmpty && custom != r.base
        if isCustom && !brainAllows(baseURL: custom, allowCleartext: allowCleartext) { return .saveUnchecked }
        guard let url = URL(string: (isCustom ? custom : r.base) + r.path) else { return .saveUnchecked }
        var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 10)
        req.httpMethod = "GET"
        for (h, v) in r.headers(k) { req.setValue(v, forHTTPHeaderField: h) }
        return .send(req, custom: isCustom)
    }

    /// The check request for a provider's own API (BrainLaunch provider name),
    /// nil when it has no key to check.
    public static func request(provider: String, key: String) -> URLRequest? {
        if case .send(let r, _) = plan(provider: provider, key: key) { return r }
        return nil
    }

    /// The HTTP status of the check -> a verdict. nil = no response at all.
    /// A custom base URL that gives no usable answer (a gateway without a
    /// models list, a server error, no connection) saves the key as not
    /// verified instead of blocking setup; a refusal is still a refusal.
    public static func verdict(status: Int?, custom: Bool = false) -> Verdict {
        guard let status else { return custom ? .notVerified : .unreachable }
        switch status {
        case 200..<300: return .valid
        case 401, 403: return .refused
        case 402, 429: return .limited
        case 400 where !custom: return .refused  // Gemini answers 400 API_KEY_INVALID
        default: return custom ? .notVerified : .unreachable
        }
    }

    /// Runs the check. `send` is the network (URLSession in the app, a stub in tests).
    public static func check(provider: String, key: String, baseURL: String? = nil, allowCleartext: Bool = false,
                             send: (URLRequest) async -> Int?) async -> Verdict {
        switch plan(provider: provider, key: key, baseURL: baseURL, allowCleartext: allowCleartext) {
        case .none: return .unreachable
        case .saveUnchecked: return .notVerified
        case .send(let r, let custom): return verdict(status: await send(r), custom: custom)
        }
    }

    /// Secondary public `/models` request for providers whose auth check lives on
    /// a different path (OpenRouter checks `/key` and lists models on `/models`).
    /// Never attaches credentials or crosses onto an unallowed host.
    public static func catalogRequest(provider: String, baseURL: String? = nil,
                                      allowCleartext: Bool = false) -> URLRequest? {
        guard let r = route(provider), let modelsPath = r.modelsPath else { return nil }
        let custom = baseURL?.trimmingCharacters(in: .whitespacesAndNewlines)
            .trimmingCharacters(in: CharacterSet(charactersIn: "/")) ?? ""
        let isCustom = !custom.isEmpty && custom != r.base
        if isCustom && !brainAllows(baseURL: custom, allowCleartext: allowCleartext) { return nil }
        guard let url = URL(string: (isCustom ? custom : r.base) + modelsPath) else { return nil }
        var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 10)
        req.httpMethod = "GET"
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        return req
    }

    /// Checks the key and extracts the available models in the same round trip
    /// (plus a public `/models` fetch for OpenRouter when the key is accepted).
    public static func inspect(
        provider: String,
        key: String,
        baseURL: String? = nil,
        allowCleartext: Bool = false,
        currentModel: String = "",
        picks: ModelPicks = .shared,
        edition: AppEdition = .openSource,
        send: (URLRequest) async -> HTTPResult
    ) async -> Inspection {
        switch plan(provider: provider, key: key, baseURL: baseURL, allowCleartext: allowCleartext) {
        case .none:
            return Inspection(verdict: .unreachable)
        case .saveUnchecked:
            return Inspection(verdict: .notVerified)
        case .send(let req, let custom):
            let primary = await send(req)
            let v = verdict(status: primary.status, custom: custom)
            guard v == .valid || v == .limited else {
                return Inspection(verdict: v)
            }
            var models = ModelCatalog.parseModels(provider: provider, data: primary.body)
            if models.isEmpty, let catalogReq = catalogRequest(provider: provider, baseURL: baseURL, allowCleartext: allowCleartext) {
                let catalogRes = await send(catalogReq)
                if let code = catalogRes.status, (200..<300).contains(code) {
                    models = ModelCatalog.parseModels(provider: provider, data: catalogRes.body)
                }
            }
            let recommended = models.isEmpty ? nil : ModelCatalog.choosePreselectedModel(
                provider: provider,
                discovered: models,
                currentModel: currentModel,
                picks: picks,
                edition: edition
            )
            return Inspection(verdict: v, models: models, recommendedModel: recommended)
        }
    }

    /// Builds a read-only GET `<base>/models` request for a local OpenAI-compatible server.
    public static func localModelsRequest(baseURL: String) -> URLRequest? {
        let base = ModelCatalog.effectiveLocalBaseURL(baseURL)
        guard let url = URL(string: base + "/models"),
              let scheme = url.scheme?.lowercased(), ["http", "https"].contains(scheme),
              let host = url.host, !host.isEmpty else { return nil }
        var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 4)
        req.httpMethod = "GET"
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        return req
    }

    /// Probes a local OpenAI-compatible server (Ollama, LM Studio, llama-server, vLLM)
    /// and returns discovered models along with the best preselected vision candidate.
    public static func inspectLocal(
        baseURL: String,
        currentModel: String = "",
        picks: ModelPicks = .shared,
        send: (URLRequest) async -> HTTPResult
    ) async -> (reachable: Bool, models: [DiscoveredModel], recommendedModel: String?) {
        guard let req = localModelsRequest(baseURL: baseURL) else {
            return (false, [], nil)
        }
        let res = await send(req)
        guard let status = res.status, (200..<300).contains(status) else {
            return (false, [], nil)
        }
        let models = ModelCatalog.parseModels(provider: "Local", data: res.body)
        let recommended = models.isEmpty ? nil : ModelCatalog.choosePreselectedModel(
            provider: "Local",
            discovered: models,
            currentModel: currentModel,
            picks: picks,
            edition: .openSource
        )
        return (true, models, recommended)
    }

    /// Builds a read-only GET `<base>/models` request for a custom OpenAI-compatible
    /// endpoint. The API key is optional; disallowed base URLs return nil.
    public static func compatibleModelsRequest(
        baseURL: String,
        key: String? = nil,
        allowCleartext: Bool = false
    ) -> URLRequest? {
        let base = normalizedCheckBase(baseURL)
        guard !base.isEmpty, brainAllows(baseURL: base, allowCleartext: allowCleartext),
              let url = URL(string: base + "/models") else { return nil }
        var req = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData, timeoutInterval: 10)
        req.httpMethod = "GET"
        req.setValue("application/json", forHTTPHeaderField: "Accept")
        let trimmedKey = key?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        if !trimmedKey.isEmpty {
            req.setValue("Bearer \(trimmedKey)", forHTTPHeaderField: "Authorization")
        }
        return req
    }

    /// Probes a custom OpenAI-compatible endpoint with an optional Bearer key.
    public static func inspectCompatible(
        baseURL: String,
        key: String? = nil,
        allowCleartext: Bool = false,
        currentModel: String = "",
        picks: ModelPicks = .shared,
        send: (URLRequest) async -> HTTPResult
    ) async -> (reachable: Bool, verdict: Verdict, models: [DiscoveredModel], recommendedModel: String?) {
        guard let req = compatibleModelsRequest(baseURL: baseURL, key: key, allowCleartext: allowCleartext) else {
            return (false, .notVerified, [], nil)
        }
        let res = await send(req)
        let v = verdict(status: res.status, custom: true)
        guard let status = res.status, (200..<300).contains(status) else {
            return (false, v, [], nil)
        }
        let models = ModelCatalog.parseModels(provider: OpenAICompatible.name, data: res.body)
        let recommended = models.isEmpty ? nil : ModelCatalog.choosePreselectedModel(
            provider: OpenAICompatible.name,
            discovered: models,
            currentModel: currentModel,
            picks: picks,
            edition: .openSource
        )
        return (true, v, models, recommended)
    }
}
