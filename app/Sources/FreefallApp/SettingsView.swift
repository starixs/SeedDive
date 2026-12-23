import FreefallClient
import FreefallCore
import SwiftUI

/// A native, keyboard navigable inspector. State lives outside each scrolling
/// pane, so moving between panes cannot lose a recording or a pending edit.
struct SettingsView: View {
    enum Pane: String, CaseIterable, Identifiable {
        case general = "General", voice = "Voice", models = "Models", safety = "Safety"
        case shortcuts = "Shortcuts", privacy = "Privacy", about = "About"
        var id: String { rawValue }
        static let sections: [Pane] = [.general, .models, .privacy, .about]

        var section: Pane {
            switch self {
            case .shortcuts: .general
            case .voice: .models
            case .safety: .privacy
            default: self
            }
        }

        var destinations: [Pane] {
            [section] + Self.allCases.filter { $0 != section && $0.section == section }
        }

        var tabTitle: String {
            switch self {
            case .general: tr("通用", "General")
            case .shortcuts: tr("快捷键", "Shortcuts")
            case .models: tr("模型与服务", "Models")
            case .voice: tr("语音", "Voice")
            case .privacy: tr("隐私与共享", "Privacy")
            case .safety: tr("安全", "Safety")
            case .about: tr("高级与关于", "Advanced & About")
            }
        }

        var title: String {
            switch self {
            case .general, .shortcuts: tr("通用与快捷键", "General & Shortcuts")
            case .models, .voice: tr("模型与语音", "Models & Voice")
            case .privacy, .safety: tr("隐私与安全", "Privacy & Safety")
            case .about: tr("高级与关于", "Advanced & About")
            }
        }
        var icon: String {
            switch self {
            case .general, .shortcuts: "slider.horizontal.3"
            case .models, .voice: "waveform"
            case .privacy, .safety: "lock"
            case .about: "info.circle"
            }
        }
    }

    @ObservedObject var state: AppState
    @Environment(\.onboardingStatic) var preview
    @StateObject var perms = PermissionsModel()
    @StateObject var mic = MicrophonePermission()
    @StateObject var appNotes = AppNotesModel()
    @ViewState var installStatus: AppInstallGuard.InstallStatus = .ok
    @ViewState var runningConflict: AppInstallGuard.RunningConflict = .none
    @ViewState var reportNote: String?
    @ViewState var noteApp = ""
    @ViewState var noteText = ""
    @ViewState var removeNotesApp: String?
    @ViewState var keyDraft = KeychainDraft()
    @ViewState var keyAccount = Doubao.key
    @ViewState var keyCheckPhase: KeyCheckPhase = .idle
    @ViewState var lastOpenSourceProvider: String?
    @ViewState var microphoneList: [AudioInputDevice] = []
    @ViewState var microphonesLoaded = false
    @ViewState var launchAtLogin = false
    @ViewState var launchNote: String?
    @ViewState var memoryContents = MemoryStore.Contents()
    @ViewState var memoryPreferenceDraft = ""
    @ViewState var memoryDraftError: String?
    @ViewState var pendingLanguage: SeedLanguage.Choice?
    @ViewState var hover: Pane?
    @ViewState var apps: [String] = []
    var selected: Pane { state.settingsPane ?? .general }

    var body: some View {
        HStack(spacing: 0) {
            sidebar.frame(width: 212)
            Rectangle().fill(P.hairline).frame(width: 1)
            VStack(alignment: .leading, spacing: 0) {
                HStack {
                    Text(selected.title).font(.system(size: 20, weight: .semibold))
                        .accessibilityAddTraits(.isHeader)
                    Spacer()
                    if selected.section == .privacy || selected.section == .general {
                        StopShortcutHint(showsAction: true)
                    }
                }.frame(height: 56).padding(.top, 16).padding(.horizontal, 28)
                Rectangle().fill(P.hairline).frame(height: 1)
                // Mount only the requested pane. Voice and model controls read device and key state.
                if selected.destinations.count > 1 {
                    SetupSegments(label: selected.title,
                                  options: selected.destinations.map { ($0, $0.tabTitle) },
                                  selection: Binding(get: { selected }, set: { state.settingsPane = $0 }))
                        .padding(.horizontal, 26).padding(.top, 14)
                }
                ScrollView {
                    VStack(alignment: .leading, spacing: 24) {
                        switch selected {
                        case .general:
                            overview
                            general
                        case .models: models
                        case .safety: safetySection
                        case .privacy: privacy
                        case .shortcuts: shortcuts
                        case .voice: voice
                        case .about:
                            about
                            brainSection
                            setup
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 26).padding(.vertical, 22)
                }
                .id(selected)
                .scrollBounceBehavior(.basedOnSize)
            }.frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        }
        .frame(width: 862, height: 622)
        .font(T.body).foregroundStyle(P.ink).background(P.surface)
        .tint(P.brand).buttonStyle(SeedSecondaryButton()).toggleStyle(SeedSwitch())
        .ignoresSafeArea()
        .onAppear {
            if !state.usesRaixis { lastOpenSourceProvider = state.provider }
            syncKeyAccount()
        }
        .onChange(of: state.provider) { _, newValue in
            if newValue != RaixisAccount.providerName { lastOpenSourceProvider = newValue }
            syncKeyAccount()
        }
    }

    private var sidebar: some View {
        VStack(alignment: .leading, spacing: 4) {
            HStack(spacing: 8) {
                SeedMark(size: 21)
                Text(tr("设置", "Settings")).font(.system(size: 19, weight: .semibold)).accessibilityAddTraits(.isHeader)
            }
                .padding(.top, 36).padding(.leading, 12).padding(.bottom, 12)
            ForEach(Pane.sections) { item in
                let current = item == selected.section
                Button { state.settingsPane = item } label: {
                    HStack(spacing: 8) {
                        Image(systemName: item.icon).font(.system(size: 14, weight: .medium)).frame(width: 18)
                        Text(item.title).font(.system(size: 13, weight: current ? .semibold : .regular))
                            .lineLimit(1).minimumScaleFactor(0.92)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .padding(.horizontal, 10).frame(height: 36)
                    .foregroundStyle(current ? P.accent : P.ink2)
                    .background(current ? P.tint : hover == item ? P.quiet : .clear, in: RoundedRectangle(cornerRadius: 8))
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain).accessibilityLabel(item.title)
                .accessibilityAddTraits(current ? .isSelected : [])
                .onHover { hover = $0 ? item : nil }
            }
            Spacer()
            VStack(alignment: .leading, spacing: 7) {
                Text(tr("桌面服务", "Desktop service")).font(T.label).foregroundStyle(P.ink2)
                statusDot
                Button {
                    state.quitApp()
                } label: {
                    Label(tr("退出 StarDive", "Quit StarDive"), systemImage: "power")
                        .font(.system(size: 12.5, weight: .medium))
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .buttonStyle(SeedSecondaryButton())
                .padding(.top, 6)
            }
            .padding(.horizontal, 12).padding(.bottom, 20)
        }.padding(.horizontal, 12).frame(maxWidth: .infinity, maxHeight: .infinity).background(P.surfaceSunken)
    }

    var statusDot: some View {
        let status: (String, Color) = {
            switch state.status {
            case .connected: return (tr("已连接", "Connected"), P.success)
            case .connecting: return (tr("连接中", "Connecting"), P.hold)
            case .unreachable: return (tr("连接中断", "Unavailable"), P.danger)
            case .off: return (tr("未连接", "Offline"), P.ink3)
            }
        }()
        return StatusTag(text: status.0, color: status.1)
    }

    private func destination(_ title: String, _ detail: String, _ pane: Pane, dot: Color? = nil) -> some View {
        Button { state.settingsPane = pane } label: {
            HStack(spacing: 12) {
                Text(title).font(T.headline).fixedSize()
                Spacer(minLength: 0)
                if let dot {
                    Circle().fill(dot).frame(width: 7, height: 7).accessibilityHidden(true)
                }
                Text(detail).font(T.body).foregroundStyle(P.ink2).multilineTextAlignment(.trailing)
                    .lineLimit(2).truncationMode(.middle)
                Image(systemName: "chevron.right").font(T.caption).foregroundStyle(P.ink3)
            }
            .frame(minHeight: 38).contentShape(Rectangle())
        }.buttonStyle(.plain)
    }

    private var currentProviderLabel: String {
        if state.usesRaixis { return tr("星图锐识", "Raixis") }
        if state.usesArk { return tr("火山方舟", "Volcengine Ark") }
        if state.provider == "Local" { return tr("本地模型", "Local") }
        return state.provider
    }

    private func providerPickerLabel(_ item: BrainLaunch.Provider) -> String {
        if item.vendor == "raixis" { return tr("星图锐识", "Raixis") }
        if item.vendor == "ark" { return tr("火山方舟", "Volcengine Ark") }
        if item.name == "Local" { return tr("本地模型 (Ollama)", "Local (Ollama)") }
        return item.name
    }

    private var overview: some View {
        let model = state.model.trimmingCharacters(in: .whitespacesAndNewlines)
        let raixisOnly = RaixisAccount.isRaixisOnly(edition: state.edition)
        let firstTitle = raixisOnly ? tr("锐识账号", "Raixis account") : tr("当前模型", "Current model")
        let firstDetail: String = {
            if state.usesRaixis {
                switch state.raixisStatus {
                case .signedIn(let p):
                    return raixisOnly
                        ? tr("\(p.label) · \(p.credits) 积分", "\(p.label) · \(p.credits) credits")
                        : tr("锐识账号 · \(p.label) · \(p.credits) 积分", "Raixis · \(p.label) · \(p.credits) credits")
                case .signingIn: return raixisOnly ? tr("正在登录…", "Signing in…") : tr("锐识账号 · 正在登录…", "Raixis · Signing in…")
                default: return raixisOnly ? tr("未登录", "Not signed in") : tr("锐识账号 · 未登录", "Raixis · Not signed in")
                }
            }
            return model.isEmpty ? state.provider : model
        }()
        return VStack(spacing: 3) {
            destination(firstTitle, firstDetail, .models,
                        dot: state.needsRaixisSignIn ? P.hold : nil)
            destination(tr("共享范围", "Sharing scope"), state.sharingScope, .privacy,
                        dot: state.needsTarget ? P.hold : nil)
            destination(tr("系统权限", "Permissions"), tr("查看授权", "Review permissions"), .privacy)
            destination(tr("打开指令框", "Open the command box"),
                        state.workingOpenShortcut?.display ?? tr("设置快捷键", "Set shortcut"), .shortcuts,
                        dot: state.openShortcutNote == nil ? nil : P.hold)
        }
    }

    @ViewBuilder var general: some View {
        PreferenceGroup(tr("操作模式", "Input mode"), icon: "cursorarrow") {
            ModeRail(mode: $state.mode, driveAllowed: state.driveConsent,
                     lockedAction: { state.settingsPane = .safety })
            PreferenceHint(state.effectiveMode.note)
            PreferenceRow(tr("执行速度", "Speed")) {
                Text(tr("稳妥", "Careful")).font(T.caption).foregroundStyle(P.ink3)
                SeedRange(value: $state.speed, ticks: 3).frame(width: 142, height: 28)
                    .accessibilityLabel(tr("执行速度", "Speed"))
                Text(tr("快速", "Fast")).font(T.caption).foregroundStyle(P.ink3)
            }
            PreferenceHint(tr("稳妥模式会在每一步后等待画面稳定。", "Careful waits for each screen change to settle."))
        }
        PreferenceGroup(tr("界面语言", "Interface language"), icon: "globe") {
            let choice = Binding<SeedLanguage.Choice>(
                get: { pendingLanguage ?? SeedLanguage.preference(in: state.defaults) },
                set: { pendingLanguage = $0; SeedLanguage.set($0, in: state.defaults) }
            )
            SetupSegments(label: tr("界面语言", "Interface language"),
                          options: SeedLanguage.Choice.allCases.map { ($0, $0.title) }, selection: choice)
            PreferenceHint(tr("下次打开 StarDive 时生效。不会更改语音识别语言或模型设置。",
                              "Applies at next launch. Your spoken language and model settings stay as they are."))
        }
        PreferenceGroup(tr("桌面指示器", "Desktop pointer"), icon: "scope") {
            Toggle(tr("指导和预览时显示指针", "Show pointer for guidance and previews"), isOn: $state.showBuddy)
        }
        PreferenceGroup(tr("屏幕标注", "Screen annotations"), icon: "pencil.tip") {
            PreferenceSwitch(tr("允许屏幕标注", "Draw on screen"),
                             tr("可显示方框、箭头、序号和答案。按 Esc 清除，点击单个标注可关闭。",
                                "Show boxes, arrows, steps and answers. Esc clears all. Click a mark to dismiss it."), $state.drawingOn)
            PreferenceSwitch(tr("让模型看到自己的标注", "Include annotations in captures"),
                             tr("有助于模型检查位置。单应用共享始终排除标注。", "Helps it verify the position. One-app sharing always excludes annotations."),
                             $state.drawingsVisible)
        }
        startupSection
    }

    var setup: some View {
        PreferenceGroup(tr("首次设置", "Setup"), icon: "rectangle.on.rectangle") {
            PreferenceRow(tr("设置向导", "Onboarding")) {
                Button(tr("重新打开", "Run again")) { state.runOnboarding() }
                    .accessibilityHint(tr("保留原有设置和授权。", "Your settings and consent stay."))
            }
        }
    }

    var safetySection: some View {
        Group {
            if !state.directRealtimeActions {
                PreferenceGroup(tr("操作确认", "Action approval"), icon: "checkmark.shield") {
                    PreferenceSwitch(tr("执行敏感操作前询问", "Ask before sensitive actions"),
                                     tr("包括发送、删除、购买、付款和输入密码。关闭后仍会在退出应用、关闭窗口或标签页前询问。",
                                        "Covers sends, deletes, purchases, payments and passwords. Quitting apps and closing windows or tabs still ask when off."),
                                     $state.confirmRisky)
                    PreferenceRow(tr("等待确认", "Confirmation timeout")) {
                        Text(tr("\(state.countdown) 秒", "\(state.countdown) s")).font(T.monoStrong)
                            .padding(.horizontal, 11).frame(height: 28).background(P.quiet, in: RoundedRectangle(cornerRadius: 8))
                        SeedCounter(label: tr("等待确认的秒数", "Seconds before declining"), value: $state.countdown, range: 1...10)
                    }
                    PreferenceHint(tr("连续语音单独等待 \(AppState.liveConfirmationSeconds) 秒。超时自动拒绝，悬停可暂停本地倒计时。", "Live voice waits \(AppState.liveConfirmationSeconds) seconds. Timeout declines. Hover pauses the local timer."))
                }
            }
            PreferenceGroup(tr("接管与停止", "Take over and stop"), icon: "hand.raised") {
                if state.directRealtimeActions {
                    PreferenceHint(tr("本机 Seed-Realtime 直接执行桌面动作，包括发送消息。连按两次 Esc 可立即停止。", "Local Seed-Realtime acts directly, including sending messages. Press Esc twice to stop."))
                }
                PreferenceSwitch(tr("允许前台控制", "Allow Drive mode"),
                                 tr("此模式会操作真实键盘和鼠标。授权后仍需手动切换模式。", "Drive uses the real mouse and keyboard. Select it separately after allowing it."),
                                 $state.driveConsent)
                PreferenceRow(tr("紧急停止", "Stop everything")) {
                    StopShortcutHint()
                }
                PreferenceRow(tr("鼠标接管灵敏度", "Pointer tolerance")) {
                    SetupSegments(label: tr("接管灵敏度", "Pointer tolerance"),
                                  options: [(PointerTolerance.sensitive, tr("灵敏","Sensitive")), (.standard, tr("标准","Standard")),
                                            (.assistive, tr("辅助","Assistive"))], selection: $state.pointerTolerance)
                        .frame(width: 275)
                }
                PreferenceHint(tr(state.pointerTolerance == .assistive ? "忽略辅助设备的轻微漂移。仅对前台与预演生效。"
                                  : state.pointerTolerance == .sensitive ? "轻微移动鼠标就会停止前台操作和预演。" : "短距离移动鼠标可停止前台操作和预演。",
                                  state.pointerTolerance.note + " Applies to Drive and Dry run."))
            }
        }
    }

    var brainSection: some View {
        PreferenceGroup(tr("运行服务", "Desktop service"), icon: "network") {
            PreferenceRow(tr("连接地址", "Service address")) {
                if state.edition == .openSource {
                    PresetURLControl(
                        title: tr("连接地址", "Service address"),
                        presets: ModelCatalog.brainURLPresets,
                        value: $state.brainURL,
                        presetSelection: ModelCatalog.brainPresetSelection,
                        placeholder: StarDive.defaultBrainURL,
                        width: 271,
                        accessibilityHint: tr("选择内置本机服务端口，或切换到自定义地址。", "Choose a local service port or enter a custom WebSocket URL.")
                    ) { state.connect() }
                } else {
                    Text(tr("由 StarDive 自动管理本机服务", "Local service managed by StarDive"))
                }
                if case .unreachable = state.status { Button(tr("重试","Retry")) { state.connect() } }
            }
            if let note = state.brainNote { PreferenceHint(note).textSelection(.enabled) }
            if state.edition == .openSource {
                PreferenceSwitch(tr("自动启动本机服务", "Start the local service automatically"),
                                 tr("仅向本应用启动的本机服务提供选定的密钥。自行启动的服务需单独配置。",
                                    "Only the local service started by this app receives the selected keys. Other services need their own credentials."),
                                 $state.autoStartBrain)
            }
        }
    }

    private func syncKeyAccount() {
        let allowed = BrainLaunch.keyAccounts(for: state.edition)
        let key = BrainLaunch.provider(named: state.provider, edition: state.edition).keyAccount ?? Doubao.key
        let resolved = allowed.contains(key) ? key : Doubao.key
        if resolved != keyAccount {
            keyDraft = KeychainDraft()
            keyCheckPhase = .idle
            keyAccount = resolved
        }
    }

    private var verifiableProviderForKeyAccount: BrainLaunch.Provider? {
        KeyCheck.provider(forKeyAccount: keyAccount, edition: state.edition)
    }

    private func verifyAndSaveSettingsKey() {
        guard keyDraft.canSave, keyCheckPhase != .checking else { return }
        guard let target = verifiableProviderForKeyAccount else {
            if keyDraft.save(using: { KeychainStore.save($0, account: keyAccount) }) {
                state.keySaved(account: keyAccount)
            }
            return
        }
        let account = keyAccount
        let raw = keyDraft.value
        keyCheckPhase = .checking
        Task { @MainActor in
            let (inspection, saved) = await state.verifyAndSaveKey(
                provider: target.name,
                keyAccount: account,
                rawKey: raw,
                save: { _ in
                    guard keyAccount == account, keyDraft.value == raw else { return false }
                    return keyDraft.save(using: { KeychainStore.save($0, account: account) })
                }
            )
            guard keyAccount == account else { return }
            if saved || (!inspection.verdict.saves && keyDraft.value == raw) {
                keyCheckPhase = .done(inspection.verdict)
            } else if keyDraft.value == raw {
                keyCheckPhase = .idle
            }
        }
    }

    private func verifySavedSettingsKey() {
        guard let target = verifiableProviderForKeyAccount, keyCheckPhase != .checking else { return }
        let account = keyAccount
        keyCheckPhase = .checking
        Task { @MainActor in
            let inspection = await state.discoverModelsForSavedKey(provider: target.name)
            guard keyAccount == account else { return }
            if let inspection {
                keyCheckPhase = .done(inspection.verdict)
            } else {
                keyCheckPhase = .idle
            }
        }
    }
    private func selectProvider(_ name: String) {
        guard state.edition.allows(providerName: name), state.provider != name else { return }
        state.providerPickedForMe = false
        state.provider = name
        state.model = ModelChoice.preselectedModel(provider: name, edition: state.edition)
        if (name == Doubao.name || name == RaixisAccount.providerName) && state.defaults.object(forKey: "doubaoLive") == nil {
            state.doubaoLive = true
        }
        syncKeyAccount()
        state.brainSettingsChanged()
    }

    private func keyAccountLabel(_ account: String) -> String {
        account == Doubao.realtimeKey ? AppState.recipientLabel(Disclosure.seedRealtimeRecipient) : account
    }

    var savedKeyStatus: Bool? {
        state.startingLocalService ? nil : state.keyIsSaved(keyAccount)
    }

    private func selectOpenSourceMode() {
        guard state.usesRaixis else { return }
        if let saved = lastOpenSourceProvider, saved != RaixisAccount.providerName {
            selectProvider(saved)
            return
        }
        if let keyed = RaixisAccount.openSourceProviders(edition: state.edition)
            .first(where: { $0.keyAccount.map(state.keyIsSaved) ?? false }) {
            selectProvider(keyed.name)
            return
        }
        selectProvider(Doubao.name)
    }

    @ViewBuilder var models: some View {
        if RaixisAccount.isRaixisOnly(edition: state.edition) {
            PreferenceGroup(tr("锐识账号与积分", "Raixis account & credits"), icon: "person.crop.circle") {
                RaixisSignInCard(state: state)
                PreferenceHint(tr("StarDive 统一通过星图锐识账号提供视觉规划、中文语音与桌面操作，按锐识积分计费，无需配置 API 密钥。",
                                  "StarDive uses your Raixis account and credits for vision planning, Chinese voice and desktop actions — no API keys needed."))
            }
        } else {
            PreferenceGroup(tr("接入方式", "Connection"), icon: "square.grid.2x2") {
                SetupSegments(
                    label: tr("接入方式", "Connection"),
                    options: [
                        (true, tr("锐识账号", "Raixis account")),
                        (false, tr("自有密钥 / 本地模型", "API key / Local model")),
                    ],
                    selection: Binding(
                        get: { state.usesRaixis },
                        set: { useRaixis in
                            if useRaixis {
                                selectProvider(RaixisAccount.providerName)
                            } else {
                                selectOpenSourceMode()
                            }
                        }
                    )
                )
                PreferenceHint(tr("可在锐识账号（按积分计费，免配密钥）与自有 API 密钥 / 本地模型之间随时切换。",
                                  "Switch freely between your Raixis account (credits, no API key) and your own API keys or local models."))
            }
            if state.usesRaixis {
                PreferenceGroup(tr("锐识账号与积分", "Raixis account & credits"), icon: "person.crop.circle") {
                    RaixisSignInCard(state: state)
                    PreferenceHint(tr("通过星图锐识账号提供视觉规划、中文语音与桌面操作，无需单独配置 API 密钥。",
                                      "Uses your Raixis account for vision planning, Chinese voice and desktop actions — no API key needed."))
                }
            } else {
                PreferenceGroup(tr("当前模型", "Current model"), icon: "square.stack.3d.up") {
                    HStack(spacing: 13) {
                        SeedMark(size: 33)
                        VStack(alignment: .leading, spacing: 4) {
                            Text(currentProviderLabel)
                                .font(.system(size: 16, weight: .semibold))
                            Text(state.recipientNames.isEmpty ? tr("仅本机处理", "On this Mac") : state.recipientNames)
                                .font(T.callout).foregroundStyle(P.ink2).lineLimit(2)
                        }
                        Spacer()
                        SeedSelect(
                            tr("选择服务商", "Provider"),
                            selection: Binding(get: { state.provider }, set: selectProvider),
                            options: RaixisAccount.openSourceProviders(edition: state.edition).map {
                                SeedSelectOption($0.name, title: providerPickerLabel($0))
                            },
                            fallbackTitle: state.provider == "Local" ? tr("本地模型 (Ollama)", "Local (Ollama)") : currentProviderLabel
                        )
                        .frame(width: 196)
                    }
                    if let issue = state.seedPlannerIssue {
                        PreferenceHint(issue.full, color: P.hold)
                        Button(tr("恢复默认桌面模型并选择实时音视频", "Restore default planner and select Live A/V")) {
                            state.restoreSeedPlannerForLive()
                            keyDraft = KeychainDraft()
                            keyAccount = Doubao.realtimeKey
                        }.buttonStyle(SeedActionLink())
                            .disabled(state.listening || state.live || state.current != nil || state.status == .connecting)
                    } else if state.missingSeedVoiceKey {
                        PreferenceHint(tr("缺少 Seed-Realtime 语音密钥", "Missing Seed-Realtime voice key"), color: P.hold)
                    }
                    PreferenceRow(tr("模型", "Model")) {
                        ModelSelectorControl(
                            state: state,
                            provider: state.provider,
                            width: 326,
                            onApply: { state.brainSettingsChanged() }
                        )
                    }
                    if state.provider == "Local" {
                        PreferenceRow(tr("服务地址", "Base URL")) {
                            PresetURLControl(
                                title: tr("本地模型服务地址", "Local server base URL"),
                                presets: ModelCatalog.localEndpointPresets,
                                value: $state.localModelBaseURL,
                                presetSelection: ModelCatalog.localPresetSelection,
                                placeholder: "http://127.0.0.1:11434/v1",
                                width: 326,
                                accessibilityHint: tr("选择常用本地模型服务地址，或填写自定义的 /v1 地址。", "Pick a local server preset or enter a custom /v1 URL.")
                            ) {
                                state.brainSettingsChanged()
                                if !preview {
                                    Task { @MainActor in await state.discoverLocalModels() }
                                }
                            }
                        }
                        PreferenceHint(tr("选择常用本机服务后点右侧刷新，可自动检测已加载的模型并预选。",
                                          "Pick a local runtime and refresh to detect loaded models automatically."))
                    }
                    if state.usesArk {
                        PreferenceHint(tr("默认模型为 \(Doubao.model)。配置密钥并检测后可直接从下拉列表选择可用模型或推理接入点（ep-*）。", "The default model is \(Doubao.model). Verify your key to choose from available models or Ark endpoints (ep-*)."))
                    } else { ModelPicksNote(provider: state.provider, model: state.model) }
                }
                PreferenceGroup(tr("API 密钥", "API keys"), icon: "key") {
                    PreferenceRow(tr("密钥归属", "Key for")) {
                        SeedSelect(
                            tr("密钥", "Key"),
                            selection: $keyAccount,
                            options: BrainLaunch.keyAccounts(for: state.edition).map {
                                SeedSelectOption($0, title: keyAccountLabel($0), monospaced: $0 != Doubao.realtimeKey)
                            },
                            fallbackTitle: keyAccountLabel(keyAccount)
                        )
                        .frame(width: 242)
                        .onChange(of: keyAccount) { _, _ in
                            keyDraft = KeychainDraft()
                            keyCheckPhase = .idle
                        }
                    }
                    let saved = savedKeyStatus
                    let checkProvider = verifiableProviderForKeyAccount
                    let discovery = checkProvider.map { state.discoveryState(for: $0.name) }
                    if saved == nil {
                        PreferenceHint(tr("连接中，密钥待检查", "Connecting, key check pending"))
                    } else if saved == true && !keyDraft.replacing {
                        HStack(spacing: 10) {
                            if discovery?.isChecking == true || keyCheckPhase == .checking {
                                ProgressView().controlSize(.small)
                                Text(tr("正在检验密钥并获取可用模型…", "Checking key and available models…"))
                                    .font(T.callout).foregroundStyle(P.ink2)
                            } else if let discovery, case .verified(let verdict, _) = discovery.phase {
                                let count = discovery.models.count
                                let label = count > 0
                                    ? tr("已验证 · \(count) 个可用模型", "Verified · \(count) models")
                                    : tr("密钥已验证", "Key verified")
                                StatusTag(text: label, color: verdict == .limited ? P.hold : P.success, symbol: "checkmark")
                            } else if let discovery, case .failed(let verdict) = discovery.phase {
                                StatusTag(text: verdict == .refused ? tr("密钥被拒绝", "Key refused") : tr("验证未通过", "Check failed"),
                                          color: P.danger, symbol: "exclamationmark.triangle.fill")
                            } else {
                                StatusTag(text: tr("已存入钥匙串", "Saved in Keychain"), color: P.success, symbol: "checkmark")
                            }
                            Spacer()
                            if checkProvider != nil {
                                Button(tr("检测可用模型", "Check & list models")) {
                                    verifySavedSettingsKey()
                                }
                                .disabled(keyCheckPhase == .checking || discovery?.isChecking == true)
                            }
                            Button(tr("更换密钥", "Replace")) {
                                keyDraft.beginReplacement()
                                keyCheckPhase = .idle
                            }
                        }
                    } else {
                        HStack(spacing: 9) {
                            SecureField(tr("粘贴密钥", "Paste an API key"), text: $keyDraft.value)
                                .modifier(SeedField())
                                .disabled(keyCheckPhase == .checking)
                                .onSubmit { verifyAndSaveSettingsKey() }
                            Button(keyCheckPhase == .checking
                                   ? tr("验证中…", "Checking…")
                                   : checkProvider != nil ? tr("验证并保存", "Check & save") : tr("保存", "Save")) {
                                verifyAndSaveSettingsKey()
                            }
                            .buttonStyle(SeedPrimaryButton())
                            .disabled(!keyDraft.canSave || keyCheckPhase == .checking)
                            if keyDraft.replacing {
                                Button(tr("取消", "Cancel")) {
                                    keyDraft = KeychainDraft()
                                    keyCheckPhase = .idle
                                }
                            }
                        }
                    }
                    if case .done(let verdict) = keyCheckPhase {
                        HStack(spacing: 8) {
                            Label(verdict.message, systemImage: verdict.saves ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                                .font(T.callout)
                                .foregroundStyle(verdict.saves ? P.success : P.danger)
                                .fixedSize(horizontal: false, vertical: true)
                            if verdict == .unreachable && keyDraft.canSave {
                                Button(tr("不验证，直接保存", "Save without checking")) {
                                    if keyDraft.save(using: { KeychainStore.save($0, account: keyAccount) }) {
                                        state.keySaved(account: keyAccount)
                                        keyCheckPhase = .done(.notVerified)
                                    }
                                }
                                .buttonStyle(SeedActionLink())
                            }
                        }
                    }
                    if keyDraft.saveFailed { PreferenceHint(tr("保存失败，请重试。", "Could not save the key. Try again."), color: P.danger) }
                    if keyAccount == Doubao.key { ArkKeyHelp() }
                    PreferenceHint(tr("配置密钥并验证后会自动检测可用模型并预选。密钥仅保存在系统钥匙串，不写入项目文件。",
                                      "Verifying a key discovers available models and preselects one automatically. Keys stay in Keychain and never touch project files."))
                }
                if state.edition.supportsChatGPTPlan {
                    PreferenceGroup(tr("订阅账号", "Account"), icon: "person.crop.circle") { ChatGPTPlanRow(state: state) }
                }
            }
        }
    }
}

struct StopShortcutHint: View {
    var showsAction = false

    var body: some View {
        HStack(spacing: 4) {
            Text(tr("1 秒内连按两次", "Press"))
            SeedKeycap(text: "Esc")
            if !SeedLanguage.chinese { Text("twice within 1 second") }
            if showsAction {
                Text(tr("即可停止任务并关麦", "to stop and mute")).foregroundStyle(P.danger)
            }
        }
        .font(T.label)
        .accessibilityElement(children: .combine)
    }
}

struct PreferenceGroup<Content: View>: View {
    let title: String
    let icon: String
    let content: Content
    init(_ title: String, icon: String, @ViewBuilder content: () -> Content) {
        self.title = title
        self.icon = icon
        self.content = content()
    }
    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(spacing: 9) {
                Image(systemName: icon).font(.system(size: 14, weight: .medium)).foregroundStyle(P.accent)
                    .frame(width: 21).accessibilityHidden(true)
                SeedFormCaption(title)
            }.accessibilityElement(children: .combine)
            Rectangle().fill(P.hairline).frame(height: 1).accessibilityHidden(true)
            content
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

struct PreferenceRow<Content: View>: View {
    let title: String
    let content: Content
    init(_ title: String, @ViewBuilder content: () -> Content) { self.title = title; self.content = content() }
    var body: some View {
        HStack(spacing: 10) {
            Text(title).font(T.body).foregroundStyle(P.ink).fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 6)
            content
        }.frame(minHeight: 28).accessibilityElement(children: .contain)
    }
}

struct PreferenceHint: View {
    let text: String
    var color: Color
    init(_ text: String, color: Color = P.ink2) { self.text = text; self.color = color }
    var body: some View {
        Text(text).font(T.callout).lineSpacing(3).foregroundStyle(color).fixedSize(horizontal: false, vertical: true)
    }
}

struct PreferenceSwitch: View {
    let title: String
    let detail: String
    @Binding var isOn: Bool
    init(_ title: String, _ detail: String, _ value: Binding<Bool>) {
        self.title = title
        self.detail = detail
        _isOn = value
    }
    var body: some View {
        Toggle(isOn: $isOn) {
            VStack(alignment: .leading, spacing: 5) {
                Text(title).font(T.body)
                PreferenceHint(detail)
            }
        }.toggleStyle(SeedSwitch()).accessibilityLabel(title).accessibilityHint(detail)
    }
}
