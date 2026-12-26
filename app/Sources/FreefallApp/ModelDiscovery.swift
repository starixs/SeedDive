import Foundation
import FreefallClient
import FreefallCore
import SwiftUI

/// Per-provider key check and live model discovery state shared across Onboarding and Settings.
struct ModelDiscoveryState: Equatable {
    enum Phase: Equatable {
        case idle
        case checking
        case verified(verdict: KeyCheck.Verdict, preselected: String?)
        case savedUnchecked
        case failed(KeyCheck.Verdict)
        case localReady(preselected: String?)
        case localUnreachable
    }

    var phase: Phase = .idle
    var models: [DiscoveredModel] = []

    var isChecking: Bool { phase == .checking }

    @MainActor var savedKeyTag: StatusTag {
        let verdict: KeyCheck.Verdict
        switch phase {
        case .verified(let result, _), .failed(let result): verdict = result
        case .savedUnchecked: verdict = .notVerified
        default:
            return StatusTag(text: tr("已存入钥匙串", "Saved in Keychain"),
                             color: P.success, symbol: "checkmark", pillFill: P.positive)
        }
        let text: String
        switch verdict {
        case .valid:
            text = models.isEmpty ? tr("密钥已验证", "Key verified")
                : tr("已验证 · \(models.count) 个模型", "Verified · \(models.count) models")
        case .limited: text = tr("调用受限或额度不足", "Rate or quota limited")
        case .notVerified: text = tr("已保存，未验证", "Saved, not verified")
        case .refused: text = tr("密钥被拒绝", "Key refused")
        case .unreachable: text = tr("验证未通过", "Check failed")
        }
        return StatusTag(text: text, color: verdict.checkColor, symbol: verdict.checkSymbol, pillFill: verdict.checkFill)
    }
}

// A key may be saved even when the service could not verify it.
extension KeyCheck.Verdict {
    var checkColor: Color { self == .valid ? P.success : saves ? P.hold : P.danger }
    var checkFill: Color { self == .valid ? P.positive : saves ? P.warning : P.negative }
    var checkSymbol: String { self == .valid ? "checkmark.circle.fill" : "exclamationmark.triangle.fill" }
}

extension AppState {
    /// Ephemeral HTTP client used for key verification and `/models` discovery.
    /// Sends no cookies and stores no cache.
    static func sendHTTP(_ request: URLRequest) async -> KeyCheck.HTTPResult {
        let config = URLSessionConfiguration.ephemeral
        if let host = request.url?.host?.lowercased(), ["127.0.0.1", "localhost", "::1"].contains(host) {
            config.connectionProxyDictionary = [:]
        }
        let session = URLSession(configuration: config)
        defer { session.finishTasksAndInvalidate() }
        guard let (data, response) = try? await session.data(for: request),
              let http = response as? HTTPURLResponse else {
            return .init(status: nil, body: Data())
        }
        return .init(status: http.statusCode, body: data)
    }

    func discoveryState(for providerName: String) -> ModelDiscoveryState {
        modelDiscovery[providerName] ?? ModelDiscoveryState()
    }

    func savedKeyWithoutChecking(for providerName: String) {
        modelDiscoveryGeneration[providerName] = nil
        modelDiscovery[providerName] = ModelDiscoveryState(phase: .savedUnchecked)
    }

    /// Don't start a queued refresh against a different address.
    @MainActor @discardableResult
    func refreshModels(for name: String) -> Task<Void, Never> {
        let revision = modelEndpointRevision[name]
        return Task { @MainActor in
            guard provider == name, modelEndpointRevision[name] == revision else { return }
            switch name {
            case "Local": await discoverLocalModels()
            case OpenAICompatible.name: await discoverCompatibleModels()
            default: _ = await discoverModelsForSavedKey(provider: name)
            }
        }
    }

    @MainActor
    private func inspectKey(_ name: String, key: String, current: String, token: UUID) async -> KeyCheck.Inspection {
        let base = KeyCheck.vendor(provider: name).flatMap { brainBaseURL(vendor: $0) }
        return await KeyCheck.inspect(
            provider: name, key: key, baseURL: base, allowCleartext: allowsCleartextBaseURL,
            currentModel: current, edition: edition
        ) { @MainActor request in
            // Some services query a separate catalog after checking the key.
            guard self.modelDiscoveryGeneration[name] == token else { return .init(status: nil) }
            return await self.performHTTPCheck(request)
        }
    }

    /// Verifies `rawKey` for `providerName`, discovers available models from the same
    /// endpoint, persists the key when accepted, and auto-preselects the best available model.
    @MainActor
    func verifyAndSaveKey(
        provider providerName: String,
        keyAccount: String,
        rawKey: String,
        replacing: Bool = false,
        save: (String) -> Bool
    ) async -> (inspection: KeyCheck.Inspection, saved: Bool) {
        let token = UUID()
        modelDiscoveryGeneration[providerName] = token
        // A failed draft must not discredit the key still stored for this provider.
        // A check superseded by this one cannot finish, so never restore its spinner.
        var prior = discoveryState(for: providerName)
        if !replacing || prior.isChecking { prior.phase = .idle }
        modelDiscovery[providerName] = ModelDiscoveryState(phase: .checking, models: prior.models)

        let current = provider == providerName ? model : ""
        let inspection = await inspectKey(providerName, key: rawKey, current: current, token: token)
        guard modelDiscoveryGeneration[providerName] == token else {
            return (inspection, false)
        }

        if inspection.verdict.saves {
            let didSave = save(rawKey)
            guard didSave else {
                modelDiscovery[providerName] = prior
                return (inspection, false)
            }
            keySaved(account: keyAccount)
            let preselected = applyDiscoveredModels(
                inspection.models,
                recommended: model == current ? inspection.recommendedModel : nil,
                for: providerName,
                verdict: inspection.verdict
            )
            return (KeyCheck.Inspection(verdict: inspection.verdict, models: inspection.models, recommendedModel: preselected), true)
        }

        modelDiscovery[providerName] = replacing ? prior : ModelDiscoveryState(phase: .failed(inspection.verdict))
        return (inspection, false)
    }

    /// Reads the saved key for `providerName` in memory, verifies it, fetches its
    /// available models, and auto-preselects a valid model when needed.
    @MainActor
    func discoverModelsForSavedKey(provider providerName: String) async -> KeyCheck.Inspection? {
        let spec = BrainLaunch.provider(named: providerName, edition: edition)
        guard let account = spec.keyAccount,
              let key = readSavedKey(account)?.trimmingCharacters(in: .whitespacesAndNewlines),
              !key.isEmpty else {
            return nil
        }

        let token = UUID()
        modelDiscoveryGeneration[providerName] = token
        var existing = discoveryState(for: providerName)
        existing.phase = .checking
        modelDiscovery[providerName] = existing

        let current = provider == providerName ? model : ""
        let inspection = await inspectKey(providerName, key: key, current: current, token: token)
        guard modelDiscoveryGeneration[providerName] == token else { return nil }

        if inspection.verdict.saves {
            let preselected = applyDiscoveredModels(
                inspection.models,
                recommended: model == current ? inspection.recommendedModel : nil,
                for: providerName,
                verdict: inspection.verdict
            )
            return KeyCheck.Inspection(verdict: inspection.verdict, models: inspection.models, recommendedModel: preselected)
        }

        modelDiscovery[providerName] = ModelDiscoveryState(phase: .failed(inspection.verdict), models: [])
        return inspection
    }

    /// Probes the configured local OpenAI-compatible server (Ollama, LM Studio,
    /// llama-server, vLLM) and preselects the best vision model when available.
    @MainActor
    func discoverLocalModels() async {
        let providerName = "Local"
        let token = UUID()
        modelDiscoveryGeneration[providerName] = token
        var existing = discoveryState(for: providerName)
        existing.phase = .checking
        modelDiscovery[providerName] = existing

        let current = provider == providerName ? model : ""
        let result = await KeyCheck.inspectLocal(
            baseURL: localModelBaseURL,
            currentModel: current,
            send: performHTTPCheck
        )
        guard modelDiscoveryGeneration[providerName] == token else { return }

        if result.reachable {
            var applied: String?
            if provider == providerName, model == current, let picked = result.recommendedModel, !picked.isEmpty {
                applied = picked
                if model != picked {
                    model = picked
                    applyBrainSettings()
                }
            }
            modelDiscovery[providerName] = ModelDiscoveryState(
                phase: .localReady(preselected: applied),
                models: result.models
            )
        } else {
            modelDiscovery[providerName] = ModelDiscoveryState(phase: .localUnreachable, models: [])
        }
    }

    /// Probes the configured custom OpenAI-compatible server with or without a saved key.
    @MainActor
    func discoverCompatibleModels() async {
        let providerName = OpenAICompatible.name
        guard let base = brainBaseURL(vendor: OpenAICompatible.vendor), !base.isEmpty else {
            modelDiscovery[providerName] = ModelDiscoveryState(phase: .idle, models: [])
            return
        }
        let token = UUID()
        modelDiscoveryGeneration[providerName] = token
        var existing = discoveryState(for: providerName)
        existing.phase = .checking
        modelDiscovery[providerName] = existing

        let savedKey = readSavedKey(OpenAICompatible.key)?.trimmingCharacters(in: .whitespacesAndNewlines)
        let current = provider == providerName ? model : ""
        let result = await KeyCheck.inspectCompatible(
            baseURL: base,
            key: (savedKey?.isEmpty == false) ? savedKey : nil,
            allowCleartext: allowsCleartextBaseURL,
            currentModel: current,
            send: performHTTPCheck
        )
        guard modelDiscoveryGeneration[providerName] == token else { return }

        if result.reachable {
            _ = applyDiscoveredModels(
                result.models,
                recommended: model == current ? result.recommendedModel : nil,
                for: providerName,
                verdict: result.verdict
            )
        } else {
            modelDiscovery[providerName] = ModelDiscoveryState(phase: .failed(result.verdict), models: [])
        }
    }

    @MainActor
    private func applyDiscoveredModels(
        _ models: [DiscoveredModel],
        recommended: String?,
        for providerName: String,
        verdict: KeyCheck.Verdict
    ) -> String? {
        var applied: String?
        if provider == providerName, let picked = recommended, !picked.isEmpty {
            applied = picked
            if model != picked {
                model = picked
                applyBrainSettings()
            }
        }
        modelDiscovery[providerName] = ModelDiscoveryState(
            phase: verdict == .notVerified ? .savedUnchecked : .verified(verdict: verdict, preselected: applied),
            models: models
        )
        return applied
    }
}

/// Selection-first model picker backed by live key-discovered models and curated
/// defaults, with an explicit "Custom model ID..." escape hatch when needed.
struct ModelSelectorControl: View {
    @ObservedObject var state: AppState
    let provider: String
    var width: CGFloat? = nil
    var accessibilityLabel: String = tr("模型名称", "Model name")
    var accessibilityHint: String = tr("从可用模型中选择，或手动输入自定义模型 ID。", "Pick an available model, or enter a custom model ID.")
    var onApply: () -> Void

    @Environment(\.onboardingStatic) private var isStatic
    @ViewState private var editingCustom = false
    @ViewState private var customDraft = ""

    private var discovery: ModelDiscoveryState { state.discoveryState(for: provider) }

    private var baseOptions: [ModelPickerOption] {
        Self.plannerOptions(
            provider: provider,
            discovered: discovery.models,
            current: state.model,
            edition: state.edition
        )
    }

    func selectModel(_ id: String) {
        guard state.provider == provider, state.model != id,
              baseOptions.contains(where: { $0.id == id }) else { return }
        state.model = id
        onApply()
    }

    private var selectOptions: [SeedSelectOption<String>] {
        let items = baseOptions.map { option in
            SeedSelectOption(option.id, title: option.title, detail: option.detail, monospaced: option.monospaced)
        }
        let customOption = SeedSelectOption(
            ModelCatalog.customSentinel,
            title: tr("高级 · 自定义模型 ID…", "Advanced · Custom model ID…"),
            detail: tr("填写推理接入点（如 ep-*）或其他模型名", "Enter a custom endpoint or model ID")
        )
        return items + [customOption]
    }

    private var currentValue: String {
        let trimmed = state.model.trimmingCharacters(in: .whitespacesAndNewlines)
        if editingCustom { return ModelCatalog.customSentinel }
        if !trimmed.isEmpty { return trimmed }
        return ModelChoice.preselectedModel(provider: provider, edition: state.edition)
    }

    private var canProbe: Bool {
        if provider == "Local" { return true }
        if provider == OpenAICompatible.name {
            return state.configuredCustomBaseURL(forVendor: OpenAICompatible.vendor) != nil
        }
        guard let account = BrainLaunch.provider(named: provider, edition: state.edition).keyAccount else { return false }
        return state.keyIsSaved(account)
    }

    private var directCustomOnly: Bool {
        provider == OpenAICompatible.name && baseOptions.isEmpty
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                if directCustomOnly {
                    Group {
                        if isStatic {
                            SetupField(text: state.model.isEmpty ? tr("输入模型 ID（如 gpt-4o-mini / qwen3-vl）", "Enter model ID") : state.model,
                                       placeholder: state.model.isEmpty, mono: true)
                        } else {
                            TextField(tr("输入模型 ID（如 gpt-4o-mini / qwen3-vl）", "Enter model ID"), text: $state.model)
                                .font(T.mono)
                                .modifier(SeedField())
                                .onSubmit { onApply() }
                        }
                    }
                    .modifier(OptionalFrameWidth(width: width))
                    .obControl(accessibilityLabel, hint: accessibilityHint, value: state.model)
                } else {
                    SeedSelect(
                        accessibilityLabel,
                        selection: Binding(
                            get: { currentValue },
                            set: { chosen in
                                if chosen == ModelCatalog.customSentinel {
                                    customDraft = state.model
                                    editingCustom = true
                                } else {
                                    editingCustom = false
                                    selectModel(chosen)
                                }
                            }
                        ),
                        options: selectOptions,
                        placeholder: tr("选择模型", "Choose a model"),
                        fallbackTitle: state.model.isEmpty ? nil : state.model
                    )
                    .modifier(OptionalFrameWidth(width: width))
                    .obControl(accessibilityLabel, hint: accessibilityHint, value: currentValue)
                }

                if !isStatic && canProbe {
                    Button {
                        state.refreshModels(for: provider)
                    } label: {
                        if discovery.isChecking {
                            ProgressView().controlSize(.small).frame(width: 14, height: 14)
                        } else {
                            Image(systemName: "arrow.clockwise").font(.system(size: 12, weight: .medium))
                        }
                    }
                    .buttonStyle(SeedIconButton(size: 30))
                    .disabled(discovery.isChecking)
                    .help(provider == "Local"
                          ? tr("检测本机已加载的模型并自动预选", "Detect local models and preselect one")
                          : provider == OpenAICompatible.name
                          ? tr("向自定义兼容地址查询可用模型列表", "Query /models on the custom endpoint")
                          : tr("检验当前密钥并刷新可用模型列表", "Check your key and refresh available models"))
                    .obControl(tr("刷新可用模型", "Refresh available models"),
                               hint: tr("向服务商查询当前密钥可用的模型并自动预选。", "Query available models and preselect the best match."))
                }
            }

            if editingCustom {
                HStack(spacing: 8) {
                    if isStatic {
                        SetupField(text: customDraft.isEmpty ? state.model : customDraft, mono: true)
                    } else {
                        TextField(tr("输入模型 ID 或接入点（如 ep-...）", "Enter model ID or endpoint"), text: $customDraft)
                            .font(T.mono)
                            .modifier(SeedField())
                            .onSubmit { commitCustom() }
                    }
                    Button(tr("应用", "Apply")) { commitCustom() }
                        .buttonStyle(SeedPrimaryButton())
                        .disabled(customDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                    Button(tr("取消", "Cancel")) { editingCustom = false }
                        .buttonStyle(SeedSecondaryButton())
                }
            }

            if let note = statusSummary {
                if let bannerFill = note.bannerFill {
                    SeedCard(padding: 10, fill: bannerFill, border: note.color.opacity(0.32)) {
                        HStack(spacing: 10) {
                            Label(note.text, systemImage: note.symbol)
                                .font(T.callout.weight(.medium))
                                .foregroundStyle(note.color)
                                .fixedSize(horizontal: false, vertical: true)
                            Spacer(minLength: 4)
                            if provider == "Local" {
                                Button(tr("重新检测", "Retry")) {
                                    guard !isStatic else { return }
                                    state.refreshModels(for: "Local")
                                }
                                .buttonStyle(SeedSecondaryButton())
                                .disabled(discovery.isChecking)
                            }
                        }
                    }
                    .modifier(OptionalFrameWidth(width: width))
                } else {
                    Label(note.text, systemImage: note.symbol)
                        .font(T.callout)
                        .foregroundStyle(note.color)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
        }
        .onChange(of: provider) { _, _ in
            editingCustom = false
        }
    }

    private func commitCustom() {
        if applyCustom(customDraft) { editingCustom = false }
    }

    @discardableResult
    func applyCustom(_ draft: String) -> Bool {
        let id = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard state.provider == provider, !id.isEmpty, !id.contains(where: \.isNewline),
              id != ModelCatalog.customSentinel else { return false }
        if state.model != id {
            state.model = id
            onApply()
        }
        return true
    }

    private var statusSummary: (text: String, symbol: String, color: Color, bannerFill: Color?)? {
        switch discovery.phase {
        case .idle:
            return nil
        case .checking:
            return (provider == "Local"
                    ? tr("正在检测本机模型列表…", "Checking local models…")
                    : tr("正在检测当前密钥可用模型…", "Checking available models…"),
                    "arrow.triangle.2.circlepath", P.ink2, nil)
        case .verified(let verdict, let preselected):
            let count = discovery.models.count
            if count > 0 {
                var text = verdict == .limited
                    ? tr("密钥可用（额度受限）· 检测到 \(count) 个模型",
                         "Key accepted (rate/quota limited) · \(count) models found")
                    : tr("已检测到 \(count) 个可用模型", "\(count) available models found")
                if let picked = preselected, picked == state.model {
                    text += tr("，已预选 \(picked)", ", preselected \(picked)")
                }
                return (text, verdict.checkSymbol, verdict.checkColor, nil)
            }
            return nil
        case .savedUnchecked, .failed:
            return nil
        case .localReady(let preselected):
            let count = discovery.models.count
            if count > 0 {
                var text = tr("本机服务已连接 · 检测到 \(count) 个模型", "Local server ready · \(count) models found")
                if let picked = preselected, picked == state.model {
                    text += tr("，已预选 \(picked)", ", preselected \(picked)")
                }
                return (text, "checkmark.circle.fill", P.success, nil)
            }
            return (tr("尚未拉取本地模型", "No local models pulled"),
                    "info.circle", P.hold, P.warning)
        case .localUnreachable:
            return (tr("未连接到本机服务", "Local server unreachable"),
                    "exclamationmark.triangle.fill", P.hold, P.warning)
        }
    }
}

/// Selection-first URL picker for local model servers or the desktop service,
/// showing well-known presets by default and opening a custom field only when requested.
struct PresetURLControl: View {
    let title: String
    let presets: [EndpointPreset]
    @Binding var value: String
    let presetSelection: (String) -> String
    let placeholder: String
    var width: CGFloat? = nil
    var accessibilityHint: String = ""
    var onApply: () -> Void

    @Environment(\.onboardingStatic) private var isStatic
    @ViewState private var customMode = false
    @ViewState private var draft = ""

    private var isCustom: Bool {
        customMode || presetSelection(value) == ModelCatalog.customSentinel
    }

    private var selectedPreset: String {
        isCustom ? ModelCatalog.customSentinel : presetSelection(value)
    }

    private var selectOptions: [SeedSelectOption<String>] {
        presets.map { SeedSelectOption($0.id, title: $0.title, detail: $0.detail) } + [
            SeedSelectOption(
                ModelCatalog.customSentinel,
                title: tr("自定义地址…", "Custom URL…"),
                detail: tr("手动填写服务地址", "Enter a custom endpoint URL")
            )
        ]
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            SeedSelect(
                title,
                selection: Binding(
                    get: { selectedPreset },
                    set: { chosen in
                        if chosen == ModelCatalog.customSentinel {
                            draft = value.isEmpty ? placeholder : value
                            customMode = true
                        } else {
                            customMode = false
                            if value != chosen {
                                value = chosen
                                onApply()
                            }
                        }
                    }
                ),
                options: selectOptions,
                placeholder: placeholder
            )
            .modifier(OptionalFrameWidth(width: width))
            .obControl(title, hint: accessibilityHint.isEmpty ? title : accessibilityHint,
                       value: value.isEmpty ? placeholder : value)

            if isCustom {
                HStack(spacing: 8) {
                    if isStatic {
                        SetupField(text: (customMode ? draft : value).isEmpty ? placeholder : (customMode ? draft : value),
                                   placeholder: (customMode ? draft : value).isEmpty,
                                   mono: true)
                    } else {
                        TextField(placeholder, text: Binding(
                            get: { customMode ? draft : value },
                            set: { newValue in
                                if customMode { draft = newValue } else { value = newValue }
                            }
                        ))
                        .font(T.mono)
                        .modifier(SeedField())
                        .onSubmit { applyCustom() }
                    }
                    Button(tr("应用", "Apply")) { applyCustom() }
                        .buttonStyle(SeedSecondaryButton())
                }
                .modifier(OptionalFrameWidth(width: width))
            }
        }
    }

    private func applyCustom() {
        let next = (customMode ? draft : value).trimmingCharacters(in: .whitespacesAndNewlines)
        value = next
        if presetSelection(next) != ModelCatalog.customSentinel {
            customMode = false
        }
        onApply()
    }
}

private struct OptionalFrameWidth: ViewModifier {
    let width: CGFloat?
    func body(content: Content) -> some View {
        if let width {
            content.frame(width: width)
        } else {
            content.frame(maxWidth: .infinity)
        }
    }
}

/// Optional (for built-in cloud vendors) or required (for OpenAI Compatible) Base URL input.
struct CustomBaseURLControl: View {
    @ObservedObject var state: AppState
    let provider: String
    var width: CGFloat? = nil
    var onApply: () -> Void

    @Environment(\.onboardingStatic) private var isStatic
    @ViewState private var draft = ""
    @ViewState private var appliedValue = ""

    private var isRequired: Bool { provider == OpenAICompatible.name }
    private var stored: String { state.customBaseURL(for: provider) }
    private var placeholder: String {
        if isRequired { return "https://api.example.com/v1" }
        return KeyCheck.defaultBaseURL(provider: provider) ?? "https://api.example.com/v1"
    }
    private var issue: String? { state.customBaseURLIssue(for: provider) }
    private var hasUnsavedChange: Bool {
        draft.trimmingCharacters(in: .whitespacesAndNewlines) != appliedValue
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 8) {
                Group {
                    if isStatic {
                        SetupField(text: stored.isEmpty ? placeholder : stored, placeholder: stored.isEmpty, mono: true)
                    } else {
                        TextField(placeholder, text: $draft)
                            .font(T.mono)
                            .modifier(SeedField())
                            .onSubmit { commit() }
                    }
                }
                .modifier(OptionalFrameWidth(width: width))
                .obControl(
                    isRequired ? tr("自定义兼容接口地址", "Custom OpenAI-compatible base URL")
                               : tr("自定义接口地址（可选）", "Custom base URL (optional)"),
                    hint: isRequired
                        ? tr("填写 OpenAI 兼容服务的 Base URL（如 https://host/v1 或本机 http://127.0.0.1:8000/v1）。",
                             "Enter an OpenAI-compatible base URL (https://host/v1 or local http://127.0.0.1:8000/v1).")
                        : tr("留空使用官方默认地址，或填写兼容中转网关的 Base URL。",
                             "Leave blank for the official API, or enter a custom gateway base URL."),
                    value: stored.isEmpty ? placeholder : stored
                )

                if !isStatic {
                    Button(tr("应用", "Apply")) { commit() }
                        .buttonStyle(SeedSecondaryButton())
                        .disabled(!hasUnsavedChange)
                    if !isRequired && !stored.isEmpty {
                        Button(tr("恢复默认", "Reset")) {
                            draft = ""
                            commit()
                        }
                        .buttonStyle(SetupTextButton(accent: false))
                    }
                }
            }
            if let issue {
                Label(issue, systemImage: "exclamationmark.triangle.fill")
                    .font(T.callout)
                    .foregroundStyle(P.danger)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .onAppear { sync() }
        .onChange(of: provider) { _, _ in sync() }
        .onChange(of: draft) { _, next in
            guard !isStatic else { return }
            state.setCustomBaseURL(next, for: provider)
        }
        .onChange(of: stored) { _, next in
            if draft.trimmingCharacters(in: .whitespacesAndNewlines) != next {
                draft = next
                appliedValue = next
            }
        }
    }

    private func sync() {
        let current = stored
        draft = current
        appliedValue = current
    }

    private func commit() {
        let next = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        draft = next
        appliedValue = next
        state.setCustomBaseURL(next, for: provider)
        onApply()
    }
}
