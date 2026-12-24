import FreefallClient
import FreefallCore
import SwiftUI

/// Where a pasted key is: not checked yet, being checked, or the answer.
enum KeyCheckPhase: Equatable {
    case idle, checking
    case done(KeyCheck.Verdict)
}

/// Step 1 keeps the selected model and its credentials together.
extension OnboardingView {
    static let manualProviders: [(value: String, title: String)] = [
        ("OpenAI", "OpenAI"), ("Anthropic", "Anthropic"), ("Gemini", "Gemini"),
        ("OpenRouter", "OpenRouter"), ("Doubao", tr("火山方舟", "Volcengine Ark")), (Bailian.name, tr("千问","Qianwen")), ("DeepSeek", "DeepSeek"),
        (OpenAICompatible.name, tr("自定义（OpenAI 兼容）", "Custom (OpenAI-compatible)")),
        ("Local", tr("本地模型 (Ollama)", "Local (Ollama)")),
    ]

    var availableManualProviders: [(value: String, title: String)] {
        Self.manualProviders.filter { state.edition.allows(providerName: $0.value) }
    }

    var chosen: BrainLaunch.Provider { BrainLaunch.provider(named: state.provider, edition: state.edition) }
    var hasKey: Bool {
        if state.usesRaixis { return state.raixisStatus.isSignedIn }
        if chosen.keyOptional { return true }
        return chosen.keyAccount.map { state.keyIsSaved($0) } ?? true
    }

    var checkingAccounts: Bool { state.agentAccounts.isEmpty || state.agentAccounts.values.contains(.checking) }
    var signedInCLIs: [AgentCLI] { AgentAccounts.signedIn(state.agentAccounts) }

    /// A selected provider must always expose its missing credential.
    var showManual: Bool {
        let manual = availableManualProviders.contains { $0.value == state.provider }
        return manualOpen ?? (manual && !state.usesSeedModel)
    }

    /// Who receives data with this provider, from the same rule as the
    /// disclosure (Live off, as it is during setup).
    func dataLine(_ provider: String) -> String {
        let model = provider == state.provider ? state.model : ModelChoice.preselectedModel(provider: provider, edition: state.edition)
        let r = Disclosure.recipients(provider: provider, model: model, liveProvider: nil,
                                      openAIKey: state.includesOpenAIKey(for: provider),
                                      localBaseURL: state.localBaseURL, voiceLocal: state.voiceStaysLocal,
                                      baseURL: { state.brainBaseURL(vendor: $0) })
        return r.isEmpty ? tr("仅在本机处理","Data stays on this Mac") : tr("接收方为\(r.map(AppState.recipientLabel).joined(separator: "、"))","Data goes to \(Disclosure.list(r))")
    }

    func pick(_ name: String) {
        let before = state.provider
        if name != RaixisAccount.providerName {
            lastOpenSourceProvider = name
        }
        state.chooseModel(name)  // restarts a running brain (Run onboarding again)
        if state.provider != before {
            manualOpen = availableManualProviders.contains { $0.value == name } && name != Doubao.name
            keyDraft = KeychainDraft()
            keyCheck = .idle
        }
    }

    func pickOpenSource() {
        guard state.usesRaixis else { return }
        if let saved = lastOpenSourceProvider, saved != RaixisAccount.providerName {
            pick(saved)
            return
        }
        if let keyed = RaixisAccount.openSourceProviders(edition: state.edition)
            .first(where: { !$0.keyOptional && ($0.keyAccount.map(state.keyIsSaved) ?? false) }) {
            pick(keyed.name)
            return
        }
        pick(Doubao.name)
    }

    func peerChoiceCard(title: String, line: String, selected: Bool, label: String, hint: String,
                        action: @escaping () -> Void) -> some View {
        let shape = RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
        return Button(action: action) {
            HStack(alignment: .top, spacing: 12) {
                VStack(alignment: .leading, spacing: 4) {
                    Text(title).font(T.title).foregroundStyle(P.ink)
                    Text(line).font(T.callout).lineSpacing(Theme.Leading.callout).foregroundStyle(P.ink2)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Spacer(minLength: 4)
                Image(systemName: selected ? "checkmark.circle.fill" : "circle")
                    .font(.system(size: 18, weight: .medium))
                    .foregroundStyle(selected ? P.ink : P.ink3)
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            .padding(16)
            .background(selected ? P.elevated : P.surfaceSunken, in: shape)
            .overlay(shape.stroke(selected ? P.ink : P.hairline, lineWidth: selected ? 1.5 : 0.75))
            .shadow(color: selected ? P.shadowPaper : .clear, radius: selected ? 4 : 0, y: selected ? 1 : 0)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityElement(children: .ignore)
        .obControl(label, hint: hint, value: selected ? tr("已选择", "Selected") : tr("未选择", "Not selected"))
        .accessibilityAddTraits(selected ? [.isButton, .isSelected] : .isButton)
    }

    /// Under the Demo model. Not "nothing leaves this Mac": with a saved key,
    /// speech to text and the safety check still go to that company.
    static let demoLine = "Demo runs on this Mac and never acts. It shows a plan and where it would act. Pick a real model to get work done."

    @ViewBuilder var agentStep: some View {
        VStack(alignment: .leading, spacing: 20) {
            if RaixisAccount.isRaixisOnly(edition: state.edition) {
                RaixisSignInCard(state: state, hero: true)
            } else {
                HStack(spacing: 12) {
                    peerChoiceCard(
                        title: tr("自有密钥 / 本地模型", "API key / Local model"),
                        line: tr("自备密钥、本地 Ollama 或自定义兼容源", "Own API key, local Ollama, or custom compatible endpoint"),
                        selected: !state.usesRaixis,
                        label: tr("接入方式，自有密钥或本地模型", "Connection: API key or local model"),
                        hint: tr("使用自有 API 密钥、自定义兼容地址、本机订阅账号或本地模型", "Use your own API key, custom endpoint, local account, or on-device model")
                    ) { pickOpenSource() }

                    peerChoiceCard(
                        title: tr("锐识账号（可选）", "Raixis account (optional)"),
                        line: tr("可选 · 登录即用，按积分计费", "Optional · Sign in with credits"),
                        selected: state.usesRaixis,
                        label: tr("接入方式，锐识账号（可选）", "Connection: Raixis account (optional)"),
                        hint: tr("可选使用锐识账号登录，按积分计费，免配 API 密钥", "Optionally sign in with your Raixis account using credits, no API key needed")
                    ) { pick(RaixisAccount.providerName) }
                }
                .fixedSize(horizontal: false, vertical: true)

                if state.usesRaixis {
                    RaixisSignInCard(state: state)
                } else {
                    SeedCard(
                        padding: 16,
                        fill: state.usesArk ? P.elevated : P.surfaceSunken,
                        border: state.usesArk ? P.accent : P.hairline,
                        lineWidth: state.usesArk ? 1.5 : 0.75,
                        elevated: state.usesArk
                    ) {
                        VStack(alignment: .leading, spacing: 12) {
                            Button { pick(Doubao.name) } label: {
                                HStack(spacing: 12) {
                                    VStack(alignment: .leading, spacing: 4) {
                                        Text(tr("火山方舟", "Volcengine Ark"))
                                            .font(T.title).foregroundStyle(P.ink)
                                        Text(tr("北京地域 API 密钥 · 看屏与语音", "Beijing API key · Screen & voice"))
                                            .font(T.callout).foregroundStyle(P.ink2)
                                    }
                                    Spacer(minLength: 8)
                                    Image(systemName: state.usesArk ? "checkmark.circle.fill" : "circle")
                                        .font(.system(size: 18, weight: .medium))
                                        .foregroundStyle(state.usesArk ? P.accent : P.ink3)
                                }
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .accessibilityElement(children: .ignore)
                            .obControl(tr("模型服务商，火山方舟", "Provider: Volcengine Ark"),
                                       hint: tr("使用自己的方舟 API 密钥", "Use your own Ark API key"),
                                       value: state.usesArk ? tr("已选择", "Selected") : tr("未选择", "Not selected"))
                            .accessibilityAddTraits(state.usesArk ? [.isButton, .isSelected] : .isButton)

                            if state.usesArk {
                                SeedInsetDivider()
                                VStack(alignment: .leading, spacing: 12) {
                                    keyRow
                                    customBaseURLRow
                                    modelRow
                                    ArkKeyHelp()
                                }
                            }
                        }
                    }

                    SeedCard(padding: 16) {
                        VStack(alignment: .leading, spacing: 14) {
                            let hasAccountBlock = state.edition.supportsLocalAgentAccounts
                                && (state.agentAccounts.values.contains(.checking)
                                    || !signedInCLIs.isEmpty
                                    || [.signedOut, .apiKeyOnly].contains(state.agentAccounts[.codex])
                                    || state.chatgptSigningIn != .idle)
                            if hasAccountBlock {
                                if state.usesArk && state.chatgptSigningIn == .idle {
                                    DisclosureGroup(tr("使用本机账号", "Use an account on this Mac"), isExpanded: $showAccounts) {
                                        signedInSection.padding(.top, 10)
                                    }
                                    .font(T.headline)
                                    .foregroundStyle(P.ink)
                                } else {
                                    signedInSection
                                }
                                SeedInsetDivider()
                            }
                            manualSection
                        }
                    }

                    if state.provider == "Demo" {
                        SeedCard(padding: 12, fill: P.surfaceSunken, border: P.hairline) {
                            HStack(spacing: 12) {
                                SetupStatus(on: true, onText: tr("离线演示", "Offline demo"))
                                Text(tr("仅预览步骤，不执行真实操作", "Previews steps without acting"))
                                    .font(T.callout)
                                    .foregroundStyle(P.ink2)
                                Spacer(minLength: 0)
                            }
                        }
                    } else {
                        HStack(spacing: 12) {
                            Button(tr("使用离线演示模型", "Use offline demo model")) { pick("Demo") }
                                .buttonStyle(SetupTextButton(accent: true))
                                .obControl(tr("使用离线演示模型", "Use offline demo model"),
                                           hint: tr("使用本机示例，无需密钥。", Self.demoLine))
                            Spacer()
                        }
                        .padding(.horizontal, 4)
                    }
                }
            }
        }
        .onAppear {
            if !state.usesRaixis {
                lastOpenSourceProvider = state.provider
            }
            if state.edition.supportsLocalAgentAccounts && state.agentAccounts.isEmpty && !isStatic {
                state.checkAgentAccounts()
            }
        }
    }

    @ViewBuilder var signedInSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                Text(tr("本机账号", "Signed in on this Mac")).font(T.headline).foregroundStyle(P.ink)
                    .obLabel(tr("本机账号", "Signed in on this Mac")).accessibilityAddTraits(.isHeader)
                Spacer()
                Button { state.checkAgentAccounts() } label: {
                    Label(tr("重新检测", "Check again"), systemImage: "arrow.clockwise")
                }
                .buttonStyle(SeedActionLink()).disabled(checkingAccounts && !state.agentAccounts.isEmpty)
                .obControl(tr("重新检测", "Check again"),
                           hint: tr("检查本机 Codex、Claude 和 Antigravity 的登录状态。", "Ask installed tools whether they are signed in."))
            }
            if checkingAccounts {
                HStack(spacing: 8) {
                    if !isStatic { ProgressView().controlSize(.small) }
                    Text(tr("正在检查登录状态…", "Checking local accounts…")).font(T.callout)
                }.foregroundStyle(P.ink2)
                .obLabel(tr("正在检查登录状态…", "Checking local accounts…"))
            } else if signedInCLIs.isEmpty {
                Text(tr("没有找到已登录的账号，可以选择火山方舟或手动配置其他服务。", "No signed-in agent found on this Mac. Set one up below."))
                    .font(T.callout).foregroundStyle(P.ink2)
                    .obLabel(tr("未找到已登录账号", "No signed-in agent found on this Mac. Set one up below."))
            }
            if !signedInCLIs.isEmpty {
                VStack(spacing: 0) {
                    ForEach(Array(signedInCLIs.enumerated()), id: \.element) { i, cli in
                        if i > 0 { Rectangle().fill(P.hairline).frame(height: 1).padding(.leading, 32) }
                        accountRow(cli)
                    }
                }
            }
            if [.signedOut, .apiKeyOnly].contains(state.agentAccounts[.codex]) || state.chatgptSigningIn != .idle {
                VStack(alignment: .leading, spacing: 6) {
                    Text(tr("这台 Mac 已安装 Codex。登录后可使用 ChatGPT 订阅。", "Sign in through Codex to use your ChatGPT plan."))
                        .font(T.callout).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
                    ChatGPTSignInControls(state: state)
                }
            }
        }
    }

    func accountIcon(_ cli: AgentCLI) -> String {
        switch cli {
        case .codex: return "bubble.left.and.text.bubble.right"
        case .claude: return "asterisk"
        case .antigravity: return "triangle"
        }
    }

    func accountRow(_ cli: AgentCLI) -> some View {
        let selected: Bool = {
            if case .provider(let name) = cli.route { return state.provider == name }
            return false
        }()
        let action = tr(cli == .codex ? "使用 ChatGPT" : cli == .claude ? "配置 Anthropic" : "配置 Gemini", cli.buttonTitle)
        return HStack(spacing: 8) {
            Image(systemName: accountIcon(cli)).font(.system(size: 14, weight: .medium)).foregroundStyle(P.accent)
                .frame(width: 24, height: 24).accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                Text(cli.accountName).font(T.headline).foregroundStyle(P.ink)
                if case .provider(let name) = cli.route {
                    Text(dataLine(name)).font(T.caption).foregroundStyle(P.ink2)
                } else {
                    Text(tr("使用独立 API 密钥，订阅不抵扣调用费用。", cli.cardLine))
                        .font(T.caption).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
                }
            }.accessibilityElement(children: .combine)
            Spacer(minLength: 5)
            if selected {
                SetupStatus(on: true, onText: tr("已选", "Selected")).obLabel(tr("已选 \(cli.accountName)", "\(cli.accountName): selected"))
            } else {
                Button(action) { use(cli) }.buttonStyle(SeedActionLink())
                    .obControl(action, hint: tr("将此账号用于模型规划", cli.cardLine))
            }
        }
        .padding(.vertical, 8)
    }

    func use(_ cli: AgentCLI) {
        guard state.agentAccounts[cli] == .signedIn else { return }
        switch cli.route {
        case .provider(let name): pick(name)
        case .manual(let name):
            pick(name)
            withAnimation(pageAnimation) { manualOpen = true }
        }
    }

    @ViewBuilder var manualSection: some View {
        VStack(alignment: .leading, spacing: 12) {
            let providers = availableManualProviders.filter { $0.value != Doubao.name }
            let selected = providers.first { $0.value == state.provider }
            let title = tr("其他模型", "Configure manually")
            let value = selected?.title ?? tr("选择服务商", "Choose provider")
            HStack(spacing: 12) {
                Text(title).font(T.headline).foregroundStyle(P.ink)
                Spacer()
                SeedSelect(
                    title,
                    selection: Binding<String?>(
                        get: { selected?.value },
                        set: { next in
                            guard let next else { return }
                            pick(next)
                            manualOpen = true
                        }
                    ),
                    options: providers.map { SeedSelectOption(Optional($0.value), title: $0.title) },
                    placeholder: tr("选择服务商", "Choose provider")
                )
                .frame(width: 224)
                .obControl(title, hint: tr("使用 API 密钥或本地模型", "Use an API key or an on-device model."), value: value)
            }
            if showManual {
                VStack(alignment: .leading, spacing: 12) {
                    if selected != nil {
                        if state.provider == "Local" {
                            localBaseURLRow
                        } else if state.provider == OpenAICompatible.name {
                            customBaseURLRow
                            keyRow
                        } else {
                            keyRow
                            customBaseURLRow
                        }
                        modelRow
                    }
                    if state.edition.supportsChatGPTPlan, !state.chatgptSignIn.usable, state.chatgptSignIn != .unchecked, state.chatgptSignIn != .missing {
                        Label(tr("ChatGPT：\(state.chatgptSignIn.displaySummary)", "ChatGPT: \(state.chatgptSignIn.displaySummary)"), systemImage: "info.circle")
                            .font(T.callout).lineSpacing(Theme.Leading.callout).foregroundStyle(P.ink2)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }
            }
        }
    }

    @ViewBuilder var keyRow: some View {
        if let account = chosen.keyAccount {
            let isSaved = state.keyIsSaved(account)
            HStack(spacing: 8) {
                if isSaved && !keyDraft.replacing {
                    let discovery = state.discoveryState(for: chosen.name)
                    let statusText: String = {
                        if case .verified(_, _) = discovery.phase, !discovery.models.isEmpty {
                            return tr("已验证 · \(discovery.models.count) 个可用模型", "Verified · \(discovery.models.count) models")
                        }
                        if keyCheck == .done(.notVerified) {
                            return tr("已保存，未验证", "Key saved, not verified")
                        }
                        return tr("已存入钥匙串", "Key saved in Keychain")
                    }()
                    SetupStatus(on: true, onText: statusText)
                    if !isStatic {
                        Button(discovery.isChecking ? tr("检测中…", "Checking…") : tr("检测可用模型", "Check models")) {
                            checkSavedKeyModels()
                        }
                        .buttonStyle(SetupTextButton(accent: true))
                        .disabled(discovery.isChecking || keyCheck == .checking)
                        .obControl(tr("检测可用模型", "Check available models"),
                                   hint: tr("检验已存密钥并自动预选可用模型。", "Checks your saved key and preselects an available model."))
                    }
                    Button(tr("更换", "Replace")) { keyDraft.beginReplacement(); keyCheck = .idle }.buttonStyle(SetupTextButton(accent: true))
                        .obControl(tr("更换密钥", "Replace key"), hint: tr("粘贴新的 \(chosen.name) 密钥", "Paste a new \(chosen.name) key"))
                    if chosen.keyOptional && !isStatic {
                        Button(tr("清除", "Clear")) {
                            KeychainStore.delete(account: account)
                            state.keyRemoved(account: account)
                            keyCheck = .idle
                        }
                        .buttonStyle(SetupTextButton(accent: false))
                    }
                } else {
                    let placeholderText = chosen.keyOptional
                        ? tr("API 密钥（可选，无鉴权服务可留空）", "API key (optional)")
                        : tr("粘贴 \(state.usesArk ? "方舟" : chosen.name) API 密钥", "Paste your \(chosen.name) key")
                    Group {
                        if isStatic {
                            SetupField(text: placeholderText, placeholder: true)
                        } else {
                            SecureField(placeholderText, text: $keyDraft.value)
                                .modifier(SeedField()).font(.body)
                                .disabled(keyCheck == .checking)
                                .onSubmit(checkAndSaveKey)
                        }
                    }
                    .obControl(tr("\(chosen.name) API 密钥", "\(chosen.name) API key"), hint: tr("回车验证并存入钥匙串。","Return verifies the key and saves it in Keychain."))
                    if keyDraft.canSave && keyCheck != .checking {
                        Button(tr("验证并保存", "Check and save"), action: checkAndSaveKey)
                            .buttonStyle(SetupPrimaryButton())
                            .obControl(tr("验证并保存密钥", "Check and save key"), hint: tr("发出不含截图的验证请求，通过后写入钥匙串。", "Checks with \(chosen.name) without a screenshot and saves to Keychain."))
                    } else {
                        Button(keyCheck == .checking ? tr("验证中", "Checking") : tr("验证并保存", "Check and save"), action: checkAndSaveKey)
                            .buttonStyle(SeedSecondaryButton())
                            .disabled(!keyDraft.canSave || keyCheck == .checking)
                            .obControl(tr("验证并保存密钥", "Check and save key"), hint: tr("发出不含截图的验证请求，通过后写入钥匙串。", "Checks with \(chosen.name) without a screenshot and saves to Keychain."))
                    }
                }
            }
            if case .done(let verdict) = keyCheck {
                SeedCard(
                    padding: 12,
                    fill: verdict.saves ? P.positive : P.negative,
                    border: (verdict.saves ? P.success : P.danger).opacity(0.32)
                ) {
                    HStack(spacing: 12) {
                        Label(verdict.message, systemImage: verdict.saves ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                            .font(T.callout.weight(.medium))
                            .lineSpacing(Theme.Leading.compact)
                            .foregroundStyle(verdict.saves ? P.success : P.danger)
                            .fixedSize(horizontal: false, vertical: true)
                            .obLabel(verdict.message)
                        Spacer(minLength: 8)
                        if verdict == .unreachable && keyDraft.canSave {
                            Button(tr("不验证，直接保存", "Save without checking")) {
                                saveKey()
                                if hasKey { keyCheck = .done(.notVerified) }
                            }
                            .buttonStyle(SeedSecondaryButton())
                            .obControl(tr("不验证，直接保存", "Save without checking"), hint: tr("跳过检查，直接存入钥匙串。", "Save to the login Keychain without verification."))
                        }
                    }
                }
            }
            if keyDraft.saveFailed {
                SeedCard(padding: 12, fill: P.negative, border: P.danger.opacity(0.32)) {
                    Label(tr("未能写入钥匙串，请重试。", "Could not save to Keychain. Try again."), systemImage: "exclamationmark.triangle.fill")
                        .font(T.callout.weight(.medium)).foregroundStyle(P.danger)
                }
            }
            if !state.usesArk && !SeedLanguage.chinese {
                Text("Get one at \(chosen.keyHint).")
                    .font(T.callout).foregroundStyle(P.ink2)
            }
        }
    }

    var customBaseURLRow: some View {
        let required = chosen.name == OpenAICompatible.name
        return HStack(alignment: .top, spacing: 12) {
            Text(required ? tr("服务地址", "Base URL") : tr("接口地址（可选）", "Base URL (opt.)"))
                .font(T.callout.weight(.medium)).foregroundStyle(P.ink2)
                .frame(width: 92, alignment: .leading)
                .padding(.top, 8)
            CustomBaseURLControl(state: state, provider: chosen.name) {
                state.applyBrainSettings()
                if !isStatic && chosen.name == OpenAICompatible.name {
                    Task { @MainActor in await state.discoverCompatibleModels() }
                }
            }
            .frame(maxWidth: .infinity)
        }
    }

    var localBaseURLRow: some View {
        HStack(alignment: .top, spacing: 12) {
            Text(tr("服务地址", "Base URL"))
                .font(T.callout.weight(.medium)).foregroundStyle(P.ink2)
                .frame(width: 60, alignment: .leading)
                .padding(.top, 8)
            PresetURLControl(
                title: tr("本地模型服务地址", "Local server base URL"),
                presets: ModelCatalog.localEndpointPresets,
                value: $state.localModelBaseURL,
                presetSelection: ModelCatalog.localPresetSelection,
                placeholder: "http://127.0.0.1:11434/v1",
                accessibilityHint: tr("选择 Ollama、LM Studio 等常用地址，或填写自定义的 /v1 地址。",
                                      "Pick Ollama, LM Studio or another preset, or enter a custom /v1 URL.")
            ) {
                state.applyBrainSettings()
                if !isStatic {
                    Task { @MainActor in await state.discoverLocalModels() }
                }
            }
            .frame(maxWidth: .infinity)
        }
    }

    var modelRow: some View {
        HStack(alignment: .top, spacing: 12) {
            Text(tr("桌面模型", "Desktop model"))
                .font(T.callout.weight(.medium)).foregroundStyle(P.ink2)
                .frame(width: 92, alignment: .leading)
                .padding(.top, 8)
            ModelSelectorControl(
                state: state,
                provider: chosen.name,
                accessibilityLabel: tr("模型名称", "Model name"),
                accessibilityHint: tr("可直接使用默认型号，或从已检测到的可用模型中选择。",
                                      "Model for \(chosen.name). Pick from discovered models or the default."),
                onApply: { state.applyBrainSettings() }
            )
            .frame(maxWidth: .infinity)
        }
    }

    /// Asks the provider whether the key works (one free request, no
    /// screenshot), discovers available models, auto-preselects a valid model,
    /// and saves the key. A refused key is not saved; with no answer the user
    /// may save it anyway.
    func checkAndSaveKey() {
        guard let account = chosen.keyAccount, keyDraft.canSave, keyCheck != .checking else { return }
        let provider = chosen.name, key = keyDraft.value
        keyCheck = .checking
        Task { @MainActor in
            let (inspection, saved) = await state.verifyAndSaveKey(
                provider: provider,
                keyAccount: account,
                rawKey: key,
                save: { _ in
                    guard state.provider == provider, keyDraft.value == key else { return false }
                    return keyDraft.save(using: { KeychainStore.save($0, account: account) })
                }
            )
            guard state.provider == provider else { return }
            if saved || (!inspection.verdict.saves && keyDraft.value == key) {
                keyCheck = .done(inspection.verdict)
            } else if keyDraft.value == key {
                keyCheck = .idle
            }
        }
    }

    func checkSavedKeyModels() {
        guard chosen.keyAccount != nil, keyCheck != .checking else { return }
        let provider = chosen.name
        keyCheck = .checking
        Task { @MainActor in
            let inspection = await state.discoverModelsForSavedKey(provider: provider)
            guard state.provider == provider else { return }
            if let inspection {
                keyCheck = .done(inspection.verdict)
            } else {
                keyCheck = .idle
            }
        }
    }

    func saveKey() {
        guard let account = chosen.keyAccount else { return }
        if keyDraft.save(using: { KeychainStore.save($0, account: account) }) {
            state.keySaved(account: account)
        }
    }
}
