import FreefallClient
import FreefallCore
import SwiftUI

/// Where a pasted key is: not checked yet, being checked, or the answer.
enum KeyCheckPhase: Equatable {
    case idle, checking
    case done(KeyCheck.Verdict)
}

/// Step 1, Agent: accounts already signed in on this Mac first ("Use
/// ChatGPT"), then Configure manually (a key into the login Keychain,
/// checked before it is saved, or Ollama on this Mac), then the Demo model.
extension OnboardingView {
    static let manualProviders: [(value: String, title: String)] = [
        ("OpenAI", "OpenAI"), ("Anthropic", "Anthropic"), ("Gemini", "Gemini"),
        ("OpenRouter", "OpenRouter"), ("Doubao", "Doubao"), (Bailian.name, tr("千问","Qianwen")), ("DeepSeek", "DeepSeek"), ("Local", "Ollama"),
    ]

    var chosen: BrainLaunch.Provider { BrainLaunch.provider(named: state.provider) }
    var hasKey: Bool { chosen.keyAccount.map { state.keyIsSaved($0) } ?? true }

    var checkingAccounts: Bool { state.agentAccounts.isEmpty || state.agentAccounts.values.contains(.checking) }
    var signedInCLIs: [AgentCLI] { AgentAccounts.signedIn(state.agentAccounts) }

    /// Open when nothing is signed in, or when a manual provider is already
    /// set up (its key saved, or Ollama). A first run on the default provider
    /// with no key and a signed-in account keeps it folded: the account comes first.
    var showManual: Bool {
        let manual = Self.manualProviders.contains { $0.value == state.provider }
        return manualOpen ?? (!state.usesArk && (signedInCLIs.isEmpty && !checkingAccounts || manual && hasKey))
    }

    /// Who receives data with this provider, from the same rule as the
    /// disclosure (Live off, as it is during setup).
    func dataLine(_ provider: String) -> String {
        let model = provider == state.provider ? state.model : ModelChoice.preselectedModel(provider: provider)
        let r = Disclosure.recipients(provider: provider, model: model, liveProvider: nil,
                                      openAIKey: ![Doubao.name, Bailian.name].contains(provider) && state.keyIsSaved("OPENAI_API_KEY"),
                                      localBaseURL: state.localBaseURL, voiceLocal: state.voiceStaysLocal)
        return r.isEmpty ? tr("仅在本机处理","Data stays on this Mac") : tr("接收方为\(r.map(AppState.recipientLabel).joined(separator: "、"))","Data goes to \(Disclosure.list(r))")
    }

    func pick(_ name: String) {
        let before = state.provider
        state.chooseModel(name)  // restarts a running brain (Run onboarding again)
        if state.provider != before {
            if name == Doubao.name { manualOpen = false }
            keyDraft = KeychainDraft()
            keyCheck = .idle
        }
    }

    /// Under the Demo model. Not "nothing leaves this Mac": with a saved key,
    /// speech to text and the safety check still go to that company.
    static let demoLine = "Demo runs on this Mac and never acts. It shows a plan and where it would act. Pick a real model to get work done."

    static let firstLookHint = "A dry run with no model, no key and no permission: SeedDive turns the words into a "
        + "scroll and shows it. Nothing moves, nothing is captured and nothing leaves this Mac."

    var firstLookLine: String? {
        switch state.firstLookState {
        case .idle: return nil
        case .running: return tr("本机服务启动中…", "Starting the local service…")
        case .done:
            let time = state.firstLookMS.map { " \($0) ms" } ?? ""
            return tr("预演完成\(time)，未移动屏幕。", "Preview finished\(time). Nothing moved.")
        case .failed(let why): return why
        }
    }

    @ViewBuilder var firstLookSection: some View {
        if state.firstLookAvailable || state.firstLookState != .idle {
            Button { state.runFirstLook() } label: {
                HStack(spacing: 10) {
                    Image(systemName: "play.circle").font(.system(size: 19)).foregroundStyle(P.accent)
                    VStack(alignment: .leading, spacing: 3) {
                        Text(state.firstLookState == .idle ? tr("先试一次「向下滚动」", "Preview “scroll down”")
                             : tr("再试一次", "Try again")).font(T.headline)
                        Text(firstLookLine ?? tr("无需密钥或权限，不采集屏幕。", "No key, permission or screen capture."))
                            .font(T.callout).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
                    }
                    Spacer()
                    Image(systemName: "arrow.right").font(T.callout).foregroundStyle(P.accent)
                }
                .padding(.horizontal, 14).padding(.vertical, 11).seedSurface()
            }.buttonStyle(.plain).disabled(state.firstLook || !state.firstLookAvailable)
                .obControl(tr("先试一次向下滚动", "See it work first: try \(AppState.instantDemoText)"),
                           hint: tr("使用本机模拟画面，无需模型、密钥或权限，数据不离开本机。", Self.firstLookHint))
        }
    }

    @ViewBuilder var agentStep: some View {
        VStack(alignment: .leading, spacing: 14) {
            VStack(alignment: .leading, spacing: 11) {
                SetupChoice(icon: "waveform", title: tr("豆包 Seed 2.2 Turbo", "Doubao Seed 2.2 Turbo"),
                            line: tr("火山方舟北京地域，支持看屏、中文语音和操作。", "Screen understanding and voice through Volcengine Ark, Beijing."),
                            selected: state.usesArk) { pick(Doubao.name) }
                    .obControl(tr("模型服务商，豆包", "Provider: Doubao"),
                               hint: tr("选择火山方舟的豆包 Seed", "Use Doubao Seed through Volcengine Ark"))
                if state.usesArk {
                    VStack(alignment: .leading, spacing: 9) {
                        keyRow
                        modelRow
                    }.padding(.horizontal, 3)
                }
            }
            if !state.usesArk { firstLookSection }
            signedInSection
            manualSection
            if state.usesArk { firstLookSection }
            if state.provider == "Demo" {
                HStack(spacing: 8) {
                    SetupStatus(on: true, onText: tr("离线体验", "Demo model"))
                    Text(tr("仅展示步骤，不会点击或输入。", "Preview only. No clicks or typing."))
                        .font(T.callout).foregroundStyle(P.ink2)
                }
            } else {
                Button(tr("使用离线体验模型", "Use the Demo model")) { pick("Demo") }
                    .buttonStyle(SetupTextButton(accent: true))
                    .obControl(tr("使用离线体验模型", "Just looking? Use the Demo model"),
                               hint: tr("使用固定示例演示操作，不需要密钥。", "Play a local example without an API key."))
            }
        }
        .onAppear { if state.agentAccounts.isEmpty && !isStatic { state.checkAgentAccounts() } }
    }

    @ViewBuilder var signedInSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 10) {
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
            } else if signedInCLIs.isEmpty {
                Text(tr("没有找到已登录的账号，可以选择豆包或手动配置其他服务。", "No signed-in agent found on this Mac. Set one up below."))
                    .font(T.callout).foregroundStyle(P.ink2)
                    .obLabel(tr("未找到已登录账号", "No signed-in agent found on this Mac. Set one up below."))
            } else {
                VStack(spacing: 0) {
                    ForEach(Array(signedInCLIs.enumerated()), id: \.element) { i, cli in
                        if i > 0 { Rectangle().fill(P.hairline).frame(height: 1).padding(.leading, 54) }
                        accountRow(cli)
                    }
                }.seedSurface()
            }
            if !checkingAccounts, [.signedOut, .apiKeyOnly].contains(state.agentAccounts[.codex]) || state.chatgptSigningIn != .idle {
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
        return HStack(spacing: 10) {
            Image(systemName: accountIcon(cli)).font(.system(size: 14, weight: .medium)).foregroundStyle(P.accent)
                .frame(width: 29, height: 29).background(P.tint, in: RoundedRectangle(cornerRadius: 9)).accessibilityHidden(true)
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
        .padding(.horizontal, 13).padding(.vertical, 9)
    }

    func use(_ cli: AgentCLI) {
        switch cli.route {
        case .provider(let name): pick(name)
        case .manual(let name):
            pick(name)
            withAnimation(pageAnimation) { manualOpen = true }
        }
    }

    @ViewBuilder var manualSection: some View {
        VStack(alignment: .leading, spacing: 9) {
            Button { withAnimation(pageAnimation) { manualOpen = !showManual } } label: {
                HStack {
                    Image(systemName: "square.stack.3d.up").foregroundStyle(P.ink2)
                    Text(tr("其他模型", "Configure manually")).font(T.headline)
                    if !state.usesArk, Self.manualProviders.contains(where: { $0.value == state.provider }) {
                        Text(state.provider == "Local" ? tr("本地模型", "Ollama / Local") : state.provider).font(T.callout).foregroundStyle(P.accent)
                    }
                    Spacer()
                    Image(systemName: showManual ? "chevron.up" : "chevron.down").font(T.caption).foregroundStyle(P.ink2)
                }.contentShape(Rectangle()).frame(minHeight: 26)
            }
            .buttonStyle(.plain)
            .obControl(tr("其他模型", "Configure manually"),
                       hint: tr("使用 API 密钥或本地模型", "Use an API key or an on-device model."),
                       value: showManual ? tr("已展开","Open") : tr("已收起","Closed"))
            if showManual {
                VStack(alignment: .leading, spacing: 10) {
                    SetupSegments(label: tr("服务商","Provider"), options: Self.manualProviders.filter { $0.value != Doubao.name },
                                  selection: Binding(get: { state.provider }, set: { pick($0) }))
                    if !state.usesArk, Self.manualProviders.contains(where: { $0.value == state.provider }) {
                        if state.provider == "Local" {
                            Text(localSetupHint)
                                .font(T.callout).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
                            localBaseURLRow
                        } else { keyRow }
                        modelRow
                        ModelPicksNote(provider: state.provider, model: state.model)
                        Text(dataLine(state.provider)).font(T.callout).foregroundStyle(P.ink2)
                    }
                    if !state.chatgptSignIn.usable, state.chatgptSignIn != .unchecked, state.chatgptSignIn != .missing {
                        Label("ChatGPT · \(state.chatgptSignIn.displaySummary)", systemImage: "info.circle")
                            .font(T.callout).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
                    }
                }.padding(12).seedSurface(fill: P.surfaceSunken)
            }
        }
    }

    @ViewBuilder var keyRow: some View {
        if let account = chosen.keyAccount {
            HStack(spacing: 10) {
                if hasKey && !keyDraft.replacing {
                    SetupStatus(on: true, onText: keyCheck == .done(.notVerified) ? tr("已保存，未验证", "Key saved, not verified") : tr("已存入钥匙串", "Key saved in Keychain"))
                    Button(tr("更换", "Replace")) { keyDraft.beginReplacement(); keyCheck = .idle }.buttonStyle(SetupTextButton(accent: true))
                        .obControl(tr("更换密钥", "Replace key"), hint: tr("粘贴新的 \(chosen.name) 密钥", "Paste a new \(chosen.name) key"))
                } else {
                    Group {
                        if isStatic {
                            SetupField(text: tr("粘贴 \(state.usesArk ? "方舟" : chosen.name) API 密钥", "Paste your \(chosen.name) key"), placeholder: true)
                        } else {
                            SecureField(tr("粘贴 \(state.usesArk ? "方舟" : chosen.name) API 密钥", "Paste your \(chosen.name) key"), text: $keyDraft.value)
                                .modifier(SeedField()).font(.body)
                                .onSubmit(checkAndSaveKey)
                        }
                    }
                    .obControl(tr("\(chosen.name) API 密钥", "\(chosen.name) API key"), hint: tr("回车验证并存入钥匙串。","Return verifies the key and saves it in Keychain."))
                    Button(keyCheck == .checking ? tr("验证中", "Checking") : tr("验证并保存", "Check and save"), action: checkAndSaveKey)
                        .buttonStyle(SetupSecondaryButton())
                        .disabled(!keyDraft.canSave || keyCheck == .checking)
                        .obControl(tr("验证并保存密钥", "Check and save key"), hint: tr("发出不含截图的验证请求，通过后写入钥匙串。", "Checks with \(chosen.name) without a screenshot and saves to Keychain."))
                }
            }
            if case .done(let verdict) = keyCheck {
                HStack(spacing: 10) {
                    Label(verdict.message, systemImage: verdict.saves ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                        .font(.callout).foregroundStyle(verdict.saves ? SetupTheme.ok : SetupTheme.ink)
                        .fixedSize(horizontal: false, vertical: true)
                        .obLabel(verdict.message)
                    if (verdict == .unreachable || verdict == .refused) && keyDraft.canSave {
                        Button(tr("不验证，直接保存", "Save without checking")) {
                            saveKey()
                            if hasKey { keyCheck = .done(.notVerified) }
                        }
                        .buttonStyle(SetupTextButton(accent: true))
                            .obControl(tr("不验证，直接保存", "Save without checking"), hint: tr("跳过检查，直接存入钥匙串。", "Save to the login Keychain without verification."))
                    }
                }
            }
            if keyDraft.saveFailed {
                Label(tr("未能写入钥匙串，请重试。", "Could not save to Keychain. Try again."), systemImage: "exclamationmark.triangle.fill")
                    .font(.callout).foregroundStyle(SetupTheme.ink)
            }
            if state.usesArk {
                HStack(spacing: 10) {
                    ArkKeyHelp()
                    Text(tr("使用北京地域的密钥，保存到本机钥匙串。", "Use a Beijing key. Saved in this Mac’s Keychain."))
                        .font(T.callout).foregroundStyle(SetupTheme.ink2).fixedSize(horizontal: false, vertical: true)
                }
            } else {
                Text(tr("密钥将保存在本机钥匙串。", "Get one at \(chosen.keyHint). Kept as \(account) in your login Keychain."))
                    .font(.callout).foregroundStyle(SetupTheme.ink2)
            }
        }
    }

    var localSetupHint: String {
        guard SeedLanguage.chinese else {
            return BrainLaunch.localPullHint(model: state.model)
                + " Or point Base URL to any local OpenAI-compatible server (llama-server, LM Studio, vLLM)."
        }
        let m = state.model.trimmingCharacters(in: .whitespacesAndNewlines)
        let name = m.isEmpty ? BrainLaunch.provider(named: "Local").defaultModel : m
        let size = name == BrainLaunch.provider(named: "Local").defaultModel ? "（约 3.3 GB）" : ""
        return "在本机运行，无需密钥、不上传云端。使用 Ollama 时请先在终端运行 ollama pull \(name)\(size)；也可直接填写本地 llama-server / LM Studio 的服务地址。"
    }

    var localBaseURLRow: some View {
        HStack(spacing: 10) {
            Text(tr("服务地址", "Base URL")).font(.system(.callout, weight: .semibold)).foregroundStyle(SetupTheme.ink2)
            Group {
                if isStatic {
                    SetupField(text: state.localModelBaseURL.isEmpty ? "http://127.0.0.1:11434/v1" : state.localModelBaseURL, mono: true)
                } else {
                    TextField("http://127.0.0.1:11434/v1", text: $state.localModelBaseURL)
                        .font(.system(.body, design: .monospaced))
                        .modifier(SeedField())
                        .onSubmit { state.applyBrainSettings() }
                }
            }
            .frame(maxWidth: .infinity)
            .obControl(tr("本地模型服务地址", "Local server base URL"),
                       hint: tr("留空默认连接本机 Ollama（11434）；可填 llama-server 等 OpenAI 兼容地址。",
                                "Leave blank for Ollama on 11434, or enter a local OpenAI-compatible URL."))
        }
    }

    var modelRow: some View {
        HStack(spacing: 10) {
            Text(tr("模型 ID", "Model")).font(.system(.callout, weight: .semibold)).foregroundStyle(SetupTheme.ink2)
            Group {
                if isStatic {
                    SetupField(text: state.model, mono: true)
                } else {
                    TextField(tr("模型 ID", "Model"), text: $state.model).font(.system(.body, design: .monospaced))
                        .modifier(SeedField())
                        .onSubmit { state.applyBrainSettings() }  // as in Settings: a running brain picks it up
                }
            }
            .frame(maxWidth: .infinity)
            .obControl(tr("模型名称", "Model name"), hint: tr("可直接使用默认型号。", "Model ID for \(chosen.name). The default is fine."))
        }
    }

    /// Asks the provider whether the key works (one free request, no
    /// screenshot), then saves it. A refused key is not saved; with no answer
    /// the user may save it anyway.
    func checkAndSaveKey() {
        guard chosen.keyAccount != nil, keyDraft.canSave, keyCheck != .checking else { return }
        let provider = chosen.name, key = keyDraft.value
        keyCheck = .checking
        Task { @MainActor in
            // Where the brain will send this key: a custom base URL (a gateway) when one is set.
            let base = KeyCheck.vendor(provider: provider).flatMap { state.brainBaseURL(vendor: $0) }
            let cleartext = ProcessInfo.processInfo.environment["FREEFALL_ALLOW_CLEARTEXT_BASE_URL"] == "1"
            let verdict = await KeyCheck.check(provider: provider, key: key, baseURL: base, allowCleartext: cleartext,
                                               send: Self.send)
            guard state.provider == provider, keyDraft.value == key else { return }  // changed meanwhile
            keyCheck = .done(verdict)
            if verdict.saves { saveKey() }
        }
    }

    func saveKey() {
        guard let account = chosen.keyAccount else { return }
        if keyDraft.save(using: { KeychainStore.save($0, account: account) }) {
            state.keySaved(account: account)
        }
    }

    /// The key check's network: an ephemeral session (no cookies, no cache).
    static func send(_ request: URLRequest) async -> Int? {
        let session = URLSession(configuration: .ephemeral)
        defer { session.finishTasksAndInvalidate() }
        guard let (_, response) = try? await session.data(for: request) else { return nil }
        return (response as? HTTPURLResponse)?.statusCode
    }
}
