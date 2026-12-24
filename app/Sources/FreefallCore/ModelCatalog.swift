import Foundation

/// A model option discovered from a provider's `/models` endpoint or shipped as
/// a curated fallback. Pure data shared by Settings, Onboarding and KeyCheck.
public struct DiscoveredModel: Equatable, Hashable, Sendable {
    public let id: String
    public let displayName: String?
    public let supportsVision: Bool?
    public let supportsTools: Bool?
    public let isRecommended: Bool

    public init(id: String, displayName: String? = nil, supportsVision: Bool? = nil,
                supportsTools: Bool? = nil, isRecommended: Bool = false) {
        self.id = id
        self.displayName = displayName
        self.supportsVision = supportsVision
        self.supportsTools = supportsTools
        self.isRecommended = isRecommended
    }
}

/// A selectable endpoint preset for local model servers or the desktop service.
public struct EndpointPreset: Equatable, Hashable, Sendable {
    public let id: String
    public let url: String
    public let zhTitle: String
    public let enTitle: String
    public let zhDetail: String
    public let enDetail: String

    public init(id: String, url: String, zhTitle: String, enTitle: String, zhDetail: String, enDetail: String) {
        self.id = id
        self.url = url
        self.zhTitle = zhTitle
        self.enTitle = enTitle
        self.zhDetail = zhDetail
        self.enDetail = enDetail
    }

    public var title: String { tr(zhTitle, enTitle) }
    public var detail: String { tr(zhDetail, enDetail) }
}

/// A ready-to-display row in a model selector dropdown.
public struct ModelPickerOption: Equatable, Hashable, Sendable {
    public let id: String
    public let title: String
    public let detail: String?
    public let monospaced: Bool
    public let isVerified: Bool

    public init(id: String, title: String, detail: String? = nil,
                monospaced: Bool = true, isVerified: Bool = false) {
        self.id = id
        self.title = title
        self.detail = detail
        self.monospaced = monospaced
        self.isVerified = isVerified
    }
}

/// Curated model presets, live `/models` response parsers, auto-preselection
/// rules, and endpoint presets so configuration forms default to choices rather
/// than blank text boxes.
public enum ModelCatalog {
    /// Sentinel value used by dropdowns when the user explicitly chooses custom entry.
    public static let customSentinel = "__stardive_custom__"

    // MARK: - Endpoint Presets

    public static let localEndpointPresets: [EndpointPreset] = [
        EndpointPreset(
            id: "",
            url: "http://127.0.0.1:11434/v1",
            zhTitle: "Ollama（本机默认）",
            enTitle: "Ollama (default)",
            zhDetail: "http://127.0.0.1:11434/v1",
            enDetail: "http://127.0.0.1:11434/v1"
        ),
        EndpointPreset(
            id: "http://127.0.0.1:1234/v1",
            url: "http://127.0.0.1:1234/v1",
            zhTitle: "LM Studio",
            enTitle: "LM Studio",
            zhDetail: "http://127.0.0.1:1234/v1",
            enDetail: "http://127.0.0.1:1234/v1"
        ),
        EndpointPreset(
            id: "http://127.0.0.1:8080/v1",
            url: "http://127.0.0.1:8080/v1",
            zhTitle: "llama-server",
            enTitle: "llama-server",
            zhDetail: "http://127.0.0.1:8080/v1",
            enDetail: "http://127.0.0.1:8080/v1"
        ),
        EndpointPreset(
            id: "http://127.0.0.1:8000/v1",
            url: "http://127.0.0.1:8000/v1",
            zhTitle: "vLLM",
            enTitle: "vLLM",
            zhDetail: "http://127.0.0.1:8000/v1",
            enDetail: "http://127.0.0.1:8000/v1"
        ),
    ]

    public static let brainURLPresets: [EndpointPreset] = [
        EndpointPreset(
            id: StarDive.defaultBrainURL,
            url: StarDive.defaultBrainURL,
            zhTitle: "本机默认服务（8765）",
            enTitle: "Local default (8765)",
            zhDetail: StarDive.defaultBrainURL,
            enDetail: StarDive.defaultBrainURL
        ),
        EndpointPreset(
            id: "ws://127.0.0.1:8766/v1/session",
            url: "ws://127.0.0.1:8766/v1/session",
            zhTitle: "本机备用端口（8766）",
            enTitle: "Local alternate (8766)",
            zhDetail: "ws://127.0.0.1:8766/v1/session",
            enDetail: "ws://127.0.0.1:8766/v1/session"
        ),
        EndpointPreset(
            id: "ws://127.0.0.1:8767/v1/session",
            url: "ws://127.0.0.1:8767/v1/session",
            zhTitle: "本机备用端口（8767）",
            enTitle: "Local alternate (8767)",
            zhDetail: "ws://127.0.0.1:8767/v1/session",
            enDetail: "ws://127.0.0.1:8767/v1/session"
        ),
    ]

    /// Maps a stored local base URL onto one of `localEndpointPresets` or `customSentinel`.
    public static func localPresetSelection(for value: String) -> String {
        let trimmed = normalizedURL(value)
        if trimmed.isEmpty { return "" }
        if trimmed == "http://127.0.0.1:11434/v1" || trimmed == "http://localhost:11434/v1" {
            return ""
        }
        if let preset = localEndpointPresets.first(where: { !$0.id.isEmpty && normalizedURL($0.id) == trimmed }) {
            return preset.id
        }
        return customSentinel
    }

    /// Maps a stored desktop service WebSocket URL onto one of `brainURLPresets` or `customSentinel`.
    public static func brainPresetSelection(for value: String) -> String {
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        if let preset = brainURLPresets.first(where: { $0.id == trimmed }) {
            return preset.id
        }
        return customSentinel
    }

    /// Effective local `/v1` base URL used for live model probing.
    public static func effectiveLocalBaseURL(_ configured: String) -> String {
        let trimmed = normalizedURL(configured)
        return trimmed.isEmpty ? "http://127.0.0.1:11434/v1" : trimmed
    }

    private static func normalizedURL(_ raw: String) -> String {
        raw.trimmingCharacters(in: .whitespacesAndNewlines)
            .trimmingCharacters(in: CharacterSet(charactersIn: "/"))
    }

    // MARK: - Curated Models

    private static let curatedIDs: [String: [String]] = [
        "Doubao": [Doubao.model],
        "OpenRouter": ["anthropic/claude-haiku-5.5", "google/gemini-3.1-flash-lite", "qwen/qwen2.5-vl-72b-instruct"],
        "OpenAI": ["gpt-6-luna", "gpt-6.1-terra"],
        "Anthropic": ["claude-haiku-5-5"],
        "Gemini": ["gemini-3.1-flash-lite", "gemini-3.8-flash", "gemini-4-neon", "gemini-4-argon", "gemini-4-carbon"],
        Bailian.name: ["qwen3-vl-plus"],
        "DeepSeek": ["deepseek-flash"],
        "Local": ["qwen3-vl:4b-instruct", "qwen3-vl:8b", "qwen2.5vl:7b"],
    ]

    /// Known-good models for `provider` when no live `/models` list has been fetched yet.
    public static func curatedModels(for provider: String, picks: ModelPicks = .shared,
                                     edition: AppEdition = .openSource) -> [DiscoveredModel] {
        let spec = BrainLaunch.provider(named: provider, edition: edition)
        if spec.vendor == OpenAICompatible.vendor { return [] }
        let primary = ModelChoice.preselectedModel(provider: spec.name, picks: picks, edition: edition)
        var ids: [String] = [primary]
        if let vendorPicks = picks.providers[spec.vendor] {
            for candidate in [vendorPicks.bestOverall, vendorPicks.bestValue, vendorPicks.bestLocal].compactMap({ $0 }) {
                if candidate.safe { ids.append(candidate.model) }
            }
        }
        ids += curatedIDs[spec.name] ?? []
        if !spec.defaultModel.isEmpty { ids.append(spec.defaultModel) }

        var seen = Set<String>()
        return ids.compactMap { raw in
            let id = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !id.isEmpty, seen.insert(id).inserted else { return nil }
            let isDefault = id == primary
            let vision: Bool? = spec.name == "Local" ? looksLikeVisionModel(id) : true
            return DiscoveredModel(id: id, displayName: nil, supportsVision: vision,
                                   supportsTools: true, isRecommended: isDefault)
        }
    }

    // MARK: - Boundary Parsing for `/models`

    private static let excludedTokens = [
        "embedding", "rerank", "moderation", "whisper", "transcribe", "dall-e",
        "gpt-image", "imagen", "sora", "veo", "babbage", "davinci", "tts",
        "audio-preview", "realtime", "paraformer", "cosyvoice", "sensevoice",
        "sambert", "wanx", "stable-diffusion", "flux", "lyria", "aqa",
        "text-search", "code-search", "similarity", "edit-001", "instruct-0914",
    ]

    static func looksLikeNonPlannerModel(_ id: String) -> Bool {
        let lower = id.lowercased()
        return excludedTokens.contains { lower.contains($0) }
    }

    static func looksLikeVisionModel(_ id: String) -> Bool {
        let lower = id.lowercased()
        if ModelChoice.visionHints.contains(where: { lower.contains($0) }) { return true }
        return lower.hasPrefix("coze-") || lower.hasPrefix("doubao-seed-") || lower.hasPrefix("ep-")
            || lower.contains("gpt-6") || lower.contains("gpt-5") || lower.contains("gpt-4o")
            || lower.contains("gpt-4.1") || lower.contains("claude-") || lower.contains("gemini-")
            || lower.contains("deepseek-flash")
    }

    /// Parses a provider's `/models` JSON payload into selectable desktop-planner
    /// candidates. Malformed or unrecognized payloads return `[]`.
    public static func parseModels(provider: String, data: Data) -> [DiscoveredModel] {
        guard !data.isEmpty,
              let root = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return []
        }
        switch provider {
        case "Gemini":
            return parseGeminiModels(root)
        case "OpenRouter":
            return parseOpenRouterModels(root)
        case "Local":
            return parseLocalModels(root)
        default:
            return parseOpenAICompatibleModels(provider: provider, root: root)
        }
    }

    private static func parseGeminiModels(_ root: [String: Any]) -> [DiscoveredModel] {
        guard let rows = root["models"] as? [[String: Any]] else { return [] }
        var seen = Set<String>()
        var out: [DiscoveredModel] = []
        for row in rows {
            guard let rawName = row["name"] as? String else { continue }
            let id = (rawName.hasPrefix("models/") ? String(rawName.dropFirst(7)) : rawName)
                .trimmingCharacters(in: .whitespacesAndNewlines)
            guard !id.isEmpty, !looksLikeNonPlannerModel(id), seen.insert(id).inserted else { continue }
            if let methods = row["supportedGenerationMethods"] as? [String],
               !methods.contains("generateContent") {
                continue
            }
            let display = (row["displayName"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            out.append(DiscoveredModel(
                id: id,
                displayName: display?.isEmpty == true ? nil : display,
                supportsVision: id.lowercased().contains("gemini"),
                supportsTools: true,
                isRecommended: false
            ))
        }
        return out
    }

    private static func parseOpenRouterModels(_ root: [String: Any]) -> [DiscoveredModel] {
        guard let rows = root["data"] as? [[String: Any]] else { return [] }
        var seen = Set<String>()
        var all: [DiscoveredModel] = []
        var sawArchitecture = false
        for row in rows {
            guard let rawID = row["id"] as? String else { continue }
            let id = rawID.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !id.isEmpty, !looksLikeNonPlannerModel(id), seen.insert(id).inserted else { continue }
            let arch = row["architecture"] as? [String: Any]
            let inputs = arch?["input_modalities"] as? [String]
            let outputs = arch?["output_modalities"] as? [String]
            if let outputs, !outputs.contains("text") { continue }
            if inputs != nil { sawArchitecture = true }
            let vision = inputs.map { $0.contains("image") }
            let params = row["supported_parameters"] as? [String]
            let tools = params.map { $0.contains("tools") }
            let display = (row["name"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
            all.append(DiscoveredModel(
                id: id,
                displayName: display?.isEmpty == true ? nil : display,
                supportsVision: vision,
                supportsTools: tools,
                isRecommended: false
            ))
        }
        guard sawArchitecture else { return all }
        let visionAndTools = all.filter { $0.supportsVision == true && $0.supportsTools != false }
        if !visionAndTools.isEmpty { return visionAndTools }
        let visionOnly = all.filter { $0.supportsVision == true }
        return visionOnly.isEmpty ? all : visionOnly
    }

    private static func parseLocalModels(_ root: [String: Any]) -> [DiscoveredModel] {
        var rawIDs: [String] = []
        if let rows = root["data"] as? [[String: Any]] {
            rawIDs += rows.compactMap { $0["id"] as? String }
        }
        if rawIDs.isEmpty, let rows = root["models"] as? [[String: Any]] {
            rawIDs += rows.compactMap { ($0["name"] as? String) ?? ($0["model"] as? String) }
        }
        var seen = Set<String>()
        return rawIDs.compactMap { raw in
            let id = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !id.isEmpty, !looksLikeNonPlannerModel(id), seen.insert(id).inserted else { return nil }
            let vision = ModelChoice.visionHints.contains { id.lowercased().contains($0) }
            return DiscoveredModel(id: id, displayName: nil, supportsVision: vision,
                                   supportsTools: nil, isRecommended: false)
        }
    }

    private static func parseOpenAICompatibleModels(provider: String, root: [String: Any]) -> [DiscoveredModel] {
        let rows: [[String: Any]]
        if let data = root["data"] as? [[String: Any]] {
            rows = data
        } else if let result = root["Result"] as? [String: Any], let items = result["Items"] as? [[String: Any]] {
            rows = items
        } else {
            return []
        }
        var seen = Set<String>()
        var out: [DiscoveredModel] = []
        for row in rows {
            guard let rawID = (row["id"] as? String) ?? (row["Id"] as? String) else { continue }
            let id = rawID.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !id.isEmpty, !looksLikeNonPlannerModel(id), seen.insert(id).inserted else { continue }
            let display = ((row["display_name"] as? String) ?? (row["name"] as? String) ?? (row["Name"] as? String))?
                .trimmingCharacters(in: .whitespacesAndNewlines)
            let vision: Bool? = looksLikeVisionModel(id) ? true : nil
            out.append(DiscoveredModel(
                id: id,
                displayName: (display == nil || display!.isEmpty || display == id) ? nil : display,
                supportsVision: vision,
                supportsTools: nil,
                isRecommended: false
            ))
        }
        return out
    }

    // MARK: - Auto-Preselection & Dropdown Ordering

    /// Picks the best model to preselect once a provider's live model list is known.
    /// Keeps `currentModel` when it is present and safe; otherwise prefers the
    /// provider's benchmark/curated default, then a vision-capable model, then the first model.
    public static func choosePreselectedModel(
        provider: String,
        discovered: [DiscoveredModel],
        currentModel: String,
        picks: ModelPicks = .shared,
        edition: AppEdition = .openSource
    ) -> String {
        let spec = BrainLaunch.provider(named: provider, edition: edition)
        let current = currentModel.trimmingCharacters(in: .whitespacesAndNewlines)
        let fallbackDefault = ModelChoice.preselectedModel(provider: spec.name, picks: picks, edition: edition)
        guard !discovered.isEmpty else {
            return current.isEmpty ? fallbackDefault : current
        }

        let ids = discovered.map(\.id)
        if !current.isEmpty, let match = ids.first(where: { $0 == current }), !picks.unsafe(match) {
            return match
        }
        if let defaultMatch = ids.first(where: { $0 == fallbackDefault }) {
            return defaultMatch
        }
        let curated = curatedModels(for: spec.name, picks: picks, edition: edition).map(\.id)
        for preferred in curated {
            if let match = ids.first(where: { $0 == preferred }), !picks.unsafe(match) {
                return match
            }
        }
        if spec.name == "Local", let vision = ModelChoice.visionModel(ids) {
            return vision
        }
        if let safeVision = discovered.first(where: { $0.supportsVision == true && $0.supportsTools != false && !picks.unsafe($0.id) }) {
            return safeVision.id
        }
        if let anyVision = discovered.first(where: { $0.supportsVision == true && !picks.unsafe($0.id) }) {
            return anyVision.id
        }
        if let safeAny = discovered.first(where: { !picks.unsafe($0.id) }) {
            return safeAny.id
        }
        return discovered[0].id
    }

    /// Builds ordered dropdown options for `provider`.
    /// When `discovered` is non-empty, verified models from the live endpoint come first,
    /// sorted with recommended & vision models at the top. Otherwise, curated presets are shown.
    public static func options(
        for provider: String,
        discovered: [DiscoveredModel],
        currentModel: String,
        picks: ModelPicks = .shared,
        edition: AppEdition = .openSource,
        chinese: Bool = SeedLanguage.chinese
    ) -> [ModelPickerOption] {
        let spec = BrainLaunch.provider(named: provider, edition: edition)
        let preferredDefault = ModelChoice.preselectedModel(provider: spec.name, picks: picks, edition: edition)
        let curated = curatedModels(for: spec.name, picks: picks, edition: edition)
        let curatedOrder = Dictionary(uniqueKeysWithValues: curated.enumerated().map { ($0.element.id, $0.offset) })
        let current = currentModel.trimmingCharacters(in: .whitespacesAndNewlines)

        func localized(_ zh: String, _ en: String) -> String { chinese ? zh : en }

        if !discovered.isEmpty {
            let sorted = discovered.sorted { lhs, rhs in
                let lRank = rank(lhs, defaultID: preferredDefault, curatedOrder: curatedOrder)
                let rRank = rank(rhs, defaultID: preferredDefault, curatedOrder: curatedOrder)
                if lRank != rRank { return lRank < rRank }
                return lhs.id.localizedCaseInsensitiveCompare(rhs.id) == .orderedAscending
            }
            return sorted.map { item in
                let tag: String
                if item.id == preferredDefault {
                    tag = spec.name == "Local"
                        ? localized("推荐 · 本机已就绪", "Recommended · Pulled")
                        : localized("推荐 · 密钥可用", "Recommended · Verified")
                } else if curatedOrder[item.id] != nil {
                    tag = spec.name == "Local"
                        ? localized("推荐 · 支持看屏", "Recommended · Vision")
                        : localized("推荐 · 密钥可用", "Recommended · Available")
                } else if item.supportsVision == true {
                    tag = spec.name == "Local"
                        ? localized("本机已拉取 · 支持看屏", "Pulled · Vision")
                        : localized("支持看屏 · 密钥可用", "Vision · Verified")
                } else {
                    tag = spec.name == "Local"
                        ? localized("本机已拉取", "Pulled locally")
                        : localized("密钥可用", "Available")
                }
                let detail = item.displayName.map { "\($0) · \(tag)" } ?? tag
                return ModelPickerOption(id: item.id, title: item.id, detail: detail,
                                         monospaced: true, isVerified: true)
            }
        }

        var out: [ModelPickerOption] = curated.map { item in
            let detail: String
            if item.id == preferredDefault {
                detail = picks.safeBestOverall(vendor: spec.vendor)?.model == item.id
                    ? localized("评测推荐 · 默认模型", "Benchmark pick · Default")
                    : localized("内置默认模型", "Default model")
            } else {
                detail = spec.name == "Local"
                    ? localized("常用本地视觉模型", "Popular local vision model")
                    : localized("常用视觉模型", "Recommended vision model")
            }
            return ModelPickerOption(id: item.id, title: item.id, detail: detail,
                                     monospaced: true, isVerified: false)
        }
        if !current.isEmpty, !out.contains(where: { $0.id == current }) {
            out.insert(ModelPickerOption(
                id: current,
                title: current,
                detail: localized("当前配置", "Current selection"),
                monospaced: true,
                isVerified: false
            ), at: 0)
        }
        return out
    }

    private static func rank(_ item: DiscoveredModel, defaultID: String, curatedOrder: [String: Int]) -> Int {
        if item.id == defaultID { return 0 }
        if let idx = curatedOrder[item.id] { return 1 + idx }
        if item.supportsVision == true && item.supportsTools != false { return 100 }
        if item.supportsVision == true { return 200 }
        return 300
    }
}
