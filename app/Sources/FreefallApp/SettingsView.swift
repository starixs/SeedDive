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

        func tabTitle(edition: AppEdition) -> String {
            let official = RaixisAccount.isRaixisOnly(edition: edition)
            switch self {
            case .general: return tr("通用", "General")
            case .shortcuts: return tr("快捷键", "Shortcuts")
            case .models: return official ? tr("账号与积分", "Account & Credits") : tr("模型与服务", "Models")
            case .voice: return tr("语音", "Voice")
            case .privacy: return tr("隐私与共享", "Privacy")
            case .safety: return tr("安全", "Safety")
            case .about: return official ? tr("关于", "About") : tr("高级与关于", "Advanced & About")
            }
        }

        func title(edition: AppEdition) -> String {
            let official = RaixisAccount.isRaixisOnly(edition: edition)
            switch self {
            case .general, .shortcuts: return tr("通用与快捷键", "General & Shortcuts")
            case .models, .voice: return official ? tr("账号与语音", "Account & Voice") : tr("模型与语音", "Models & Voice")
            case .privacy, .safety: return tr("隐私与安全", "Privacy & Safety")
            case .about: return official ? tr("关于", "About") : tr("高级与关于", "Advanced & About")
            }
        }

        func icon(edition: AppEdition) -> String {
            let official = RaixisAccount.isRaixisOnly(edition: edition)
            switch self {
            case .general, .shortcuts: return "slider.horizontal.3"
            case .models, .voice: return official ? "person.crop.circle" : "waveform"
            case .privacy, .safety: return "lock"
            case .about: return "info.circle"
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
    @ViewState var showSharingDetails = false
    @ViewState var showDiagnosticDetails = false
    @ViewState var showOptionalKeys = false
    @ViewState var showLocalSpeech = false
    @ViewState var updateSpeaker = false
    @ViewState var showSpeakerProfile = false
    @ViewState var hover: Pane?
    @ViewState var apps: [String] = []
    var selected: Pane { state.settingsPane ?? .general }

    var body: some View {
        HStack(spacing: 0) {
            sidebar.frame(width: 216)
            Rectangle().fill(P.hairline).frame(width: 0.75)
            VStack(alignment: .leading, spacing: 0) {
                HStack(spacing: 12) {
                    Text(selected.title(edition: state.edition))
                        .font(T.pageTitle)
                        .tracking(-0.2)
                        .accessibilityAddTraits(.isHeader)
                    Spacer()
                    if selected.section == .privacy || selected.section == .general {
                        StopShortcutHint(showsAction: true)
                    }
                }
                .frame(height: 56)
                .padding(.top, 12)
                .padding(.horizontal, 24)
                SeedInsetDivider()
                // Mount only the requested pane. Voice and model controls read device and key state.
                if selected.destinations.count > 1 {
                    SetupSegments(label: selected.title(edition: state.edition),
                                  options: selected.destinations.map { ($0, $0.tabTitle(edition: state.edition)) },
                                  selection: Binding(get: { selected }, set: { state.settingsPane = $0 }))
                        .frame(width: selected.section == .models && !SeedLanguage.chinese ? 320 : 248)
                        .padding(.horizontal, 24)
                        .padding(.top, 16)
                }
                ScrollView {
                    VStack(alignment: .leading, spacing: 20) {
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
                    .padding(.horizontal, 24)
                    .padding(.vertical, 20)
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
                SeedMark(size: 22)
                Text(tr("设置", "Settings"))
                    .font(.system(size: 18, weight: .semibold))
                    .tracking(-0.2)
                    .accessibilityAddTraits(.isHeader)
            }
            .padding(.top, 36)
            .padding(.horizontal, 8)
            .padding(.bottom, 16)
            ForEach(Pane.sections) { item in
                let current = item == selected.section
                let title = item.title(edition: state.edition)
                let shape = RoundedRectangle(cornerRadius: Theme.Radius.control, style: .continuous)
                Button { state.settingsPane = item } label: {
                    HStack(spacing: 10) {
                        Image(systemName: item.icon(edition: state.edition))
                            .font(.system(size: 13.5, weight: .medium))
                            .foregroundStyle(current ? P.accent : P.ink2)
                            .frame(width: 18)
                        Text(title)
                            .font(.system(size: 13, weight: current ? .semibold : .medium))
                            .foregroundStyle(current ? P.ink : P.ink2)
                            .lineLimit(1).minimumScaleFactor(0.92)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .padding(.horizontal, 10)
                    .frame(height: 36)
                    .background {
                        if current {
                            shape.fill(P.elevated)
                                .shadow(color: P.shadowPaper, radius: 3, y: 1)
                            shape.stroke(P.hairline, lineWidth: 0.75)
                        } else if hover == item {
                            shape.fill(P.quiet)
                        }
                    }
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain).accessibilityLabel(title)
                .accessibilityAddTraits(current ? .isSelected : [])
                .onHover { hover = $0 ? item : nil }
            }
            Spacer()
            VStack(alignment: .leading, spacing: 8) {
                SeedInsetDivider().padding(.bottom, 4)
                Text(RaixisAccount.isRaixisOnly(edition: state.edition)
                     ? tr("运行状态", "Status")
                     : tr("桌面服务", "Desktop service"))
                    .font(T.caption)
                    .foregroundStyle(P.ink3)
                statusDot
                Button {
                    state.showFeedback(UserFeedback.Context(source: .settings))
                } label: {
                    Label(tr("反馈与报障…", "Feedback…"), systemImage: "bubble.left.and.exclamationmark.bubble.right")
                        .font(.system(size: 12.5, weight: .medium))
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .buttonStyle(SeedSecondaryButton())
                .padding(.top, 4)
                Button {
                    state.quitApp()
                } label: {
                    Label(tr("退出 StarDive", "Quit StarDive"), systemImage: "power")
                        .font(.system(size: 12.5, weight: .medium))
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .buttonStyle(SeedSecondaryButton())
            }
            .padding(.horizontal, 8)
            .padding(.bottom, 16)
        }
        .padding(.horizontal, 12)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(P.surfaceSunken)
    }

    var statusDot: some View {
        let official = RaixisAccount.isRaixisOnly(edition: state.edition)
        let status: (String, Color, Color) = {
            switch state.status {
            case .connected: return (official ? tr("已就绪", "Ready") : tr("已连接", "Connected"), P.success, P.positive)
            case .connecting: return (tr("连接中", "Connecting"), P.hold, P.warning)
            case .unreachable: return (tr("连接中断", "Unavailable"), P.danger, P.negative)
            case .off: return (tr("未连接", "Offline"), P.ink2, P.quiet)
            }
        }()
        return StatusTag(text: status.0, color: status.1, pillFill: status.2)
    }

    private func destination(_ title: String, _ detail: String, _ pane: Pane, dot: Color? = nil) -> some View {
        Button { state.settingsPane = pane } label: {
            HStack(spacing: 12) {
                Text(title).font(T.headline).foregroundStyle(P.ink).fixedSize()
                Spacer(minLength: 12)
                if let dot {
                    Circle().fill(dot).frame(width: 7, height: 7).accessibilityHidden(true)
                }
                Text(detail)
                    .font(T.callout)
                    .foregroundStyle(P.ink2)
                    .multilineTextAlignment(.trailing)
                    .lineLimit(2)
                    .truncationMode(.middle)
                Image(systemName: "chevron.right")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(P.ink3)
            }
            .padding(.horizontal, 16)
            .frame(minHeight: 44)
            .contentShape(Rectangle())
        }.buttonStyle(.plain)
    }

    private var currentProviderLabel: String {
        if state.usesRaixis { return tr("星图锐识", "Raixis") }
        if state.usesArk { return tr("火山方舟", "Volcengine Ark") }
        if state.provider == Bailian.name { return tr("千问", "Qwen (China)") }
        if state.provider == OpenAICompatible.name { return tr("自定义（OpenAI 兼容）", "Custom (OpenAI-compatible)") }
        if state.provider == "Local" { return tr("本地模型", "Local") }
        return state.provider
    }

    private func providerPickerLabel(_ item: BrainLaunch.Provider) -> String {
        if item.vendor == "raixis" { return tr("星图锐识（可选）", "Raixis (optional)") }
        if item.vendor == "ark" { return tr("火山方舟", "Volcengine Ark") }
        if item.name == Bailian.name { return tr("千问", "Qwen (China)") }
        if item.name == OpenAICompatible.name { return tr("自定义（OpenAI 兼容）", "Custom (OpenAI-compatible)") }
        if item.name == "Local" { return tr("本地模型 (Ollama)", "Local (Ollama)") }
        return item.name
    }

    @ViewBuilder private var overview: some View {
        let model = state.model.trimmingCharacters(in: .whitespacesAndNewlines)
        let raixisOnly = RaixisAccount.isRaixisOnly(edition: state.edition)
        let lowCreditProfile: RaixisAccount.Profile? = {
            guard state.usesRaixis, case .signedIn(let p) = state.raixisStatus,
                  p.credits <= 0 || p.creditDebt > 0 else { return nil }
            return p
        }()
        let showsDirectBanner = raixisOnly && (state.needsRaixisSignIn || lowCreditProfile != nil)
        let firstTitle = raixisOnly ? tr("锐识账号", "Raixis account") : tr("当前模型", "Current model")
        let firstDetail: String = {
            if state.usesRaixis {
                switch state.raixisStatus {
                case .signedIn(let p):
                    let low = p.credits <= 0 || p.creditDebt > 0
                    if low {
                        return raixisOnly
                            ? tr("\(p.label) · 积分不足", "\(p.label) · Out of credits")
                            : tr("锐识账号 · \(p.label) · 积分不足", "Raixis · \(p.label) · Out of credits")
                    }
                    return raixisOnly
                        ? tr("\(p.label) · \(p.credits) 积分", "\(p.label) · \(p.credits) credits")
                        : tr("锐识账号 · \(p.label) · \(p.credits) 积分", "Raixis · \(p.label) · \(p.credits) credits")
                case .signingIn: return raixisOnly ? tr("正在登录…", "Signing in…") : tr("锐识账号 · 正在登录…", "Raixis · Signing in…")
                default: return raixisOnly ? tr("未登录", "Not signed in") : tr("锐识账号 · 未登录", "Raixis · Not signed in")
                }
            }
            return model.isEmpty ? state.provider : model
        }()
        if raixisOnly && state.needsRaixisSignIn {
            SeedCard(padding: 12, fill: P.tint, border: P.accent.opacity(0.25)) {
                HStack(spacing: 12) {
                    Label(tr("未登录锐识账号", "Not signed in to Raixis"), systemImage: "person.crop.circle")
                        .font(T.headline)
                        .foregroundStyle(P.ink)
                    Spacer(minLength: 8)
                    Button(tr("立即登录", "Sign in")) {
                        state.signInRaixis()
                    }
                    .buttonStyle(SeedPrimaryButton())
                }
            }
        } else if raixisOnly, let profile = lowCreditProfile {
            SeedCard(padding: 12, fill: P.warning, border: P.hold.opacity(0.32)) {
                HStack(spacing: 12) {
                    Label(profile.creditDebt > 0
                          ? tr("\(profile.label) · 欠费 \(profile.creditDebt) 积分", "\(profile.label) · Owes \(profile.creditDebt) credits")
                          : tr("\(profile.label) · 积分余额不足", "\(profile.label) · Out of credits"),
                          systemImage: "exclamationmark.triangle.fill")
                        .font(T.headline)
                        .foregroundStyle(P.hold)
                    Spacer(minLength: 8)
                    Button(tr("立即充值", "Top up now")) {
                        NSWorkspace.shared.open(profile.rechargeURL)
                    }
                    .buttonStyle(SeedPrimaryButton())
                }
            }
        }
        SeedCard(padding: 0) {
            VStack(spacing: 0) {
                if !showsDirectBanner {
                    destination(firstTitle, firstDetail, .models,
                                dot: (state.needsRaixisSignIn || lowCreditProfile != nil) ? P.hold : nil)
                    SeedInsetDivider(leading: 16)
                }
                if state.edition == .openSource {
                    let detail = state.usesRaixis ? accountVoiceTitle
                        : state.usesSkydive ? tr("多步任务", "Multi-step tasks") : tr("标准", "Standard")
                    destination(tr("连续语音", "Live voice"), detail, .voice)
                    SeedInsetDivider(leading: 16)
                }
                destination(tr("共享范围", "Sharing scope"), state.sharingScope, .privacy,
                            dot: state.needsTarget ? P.hold : nil)
                SeedInsetDivider(leading: 16)
                destination(tr("系统权限", "Permissions"), tr("查看授权", "Review permissions"), .privacy)
                SeedInsetDivider(leading: 16)
                destination(state.usesPushToTalkShortcut ? tr("打开指令框", "Open the command box") : tr("收音快捷键", "Voice shortcut"),
                            state.workingPrimaryVoiceShortcut?.display ?? tr("设置快捷键", "Set shortcut"), .shortcuts,
                            dot: (state.usesPushToTalkShortcut ? state.openShortcutNote != nil : (state.voiceShortcutNote != nil || state.taskShortcutNote != nil)) ? P.hold : nil)
            }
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
        }
        PreferenceGroup(tr("界面语言", "Interface language"), icon: "globe") {
            let choice = Binding<SeedLanguage.Choice>(
                get: { pendingLanguage ?? SeedLanguage.preference(in: state.defaults) },
                set: { pendingLanguage = $0; SeedLanguage.set($0, in: state.defaults) }
            )
            SetupSegments(label: tr("界面语言", "Interface language"),
                          options: SeedLanguage.Choice.allCases.map { ($0, $0.title) }, selection: choice)
            if pendingLanguage != nil {
                PreferenceHint(tr("下次打开 StarDive 时生效。", "Applies at next launch."), color: P.accent)
            }
        }
        PreferenceGroup(tr("桌面指示器", "Desktop pointer"), icon: "scope") {
            Toggle(tr("指导和预览时显示指针", "Show pointer for guidance and previews"), isOn: $state.showBuddy)
        }
        PreferenceGroup(tr("屏幕标注", "Screen annotations"), icon: "pencil.tip") {
            PreferenceSwitch(tr("允许屏幕标注", "Draw on screen"),
                             tr("按 Esc 清除，点击单个标注可关闭。", "Esc clears all. Click a mark to dismiss."), $state.drawingOn)
            PreferenceSwitch(tr("让模型看到自己的标注", "Include annotations in captures"),
                             tr("单应用共享时自动排除标注。", "Automatically excluded in one-app sharing."),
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
                                     tr("本机任务仅在付款、购买等消费操作和删除前询问。发送消息无需授权。",
                                        "For local tasks, ask only before spending money or deleting. Sending messages does not require approval."),
                                     $state.confirmRisky)
                    PreferenceRow(tr("等待确认", "Confirmation timeout")) {
                        Text(tr("\(state.countdown) 秒", "\(state.countdown) s")).font(T.monoStrong)
                            .padding(.horizontal, 11).frame(height: 28).background(P.quiet, in: RoundedRectangle(cornerRadius: 8))
                        SeedCounter(label: tr("等待确认的秒数", "Seconds before declining"), value: $state.countdown, range: 1...10)
                    }
                    PreferenceHint(tr("超时自动拒绝，悬停可暂停倒计时。", "Timeout declines. Hover pauses the timer."))
                }
            }
            PreferenceGroup(tr("接管与停止", "Take over and stop"), icon: "hand.raised") {
                if state.directRealtimeActions {
                    PreferenceHint(tr("本机 Seed-Realtime 直接执行桌面动作，连按两次 Esc 可立即停止。", "Local Seed-Realtime acts directly. Press Esc twice to stop."))
                }
                PreferenceSwitch(tr("允许前台控制", "Allow Drive mode"),
                                 tr("允许操控真实键鼠", "Control real mouse and keyboard"),
                                 $state.driveConsent)
                PreferenceRow(tr("暂停与紧急停止", "Pause & emergency stop")) {
                    StopShortcutHint()
                }
                PreferenceRow(tr("鼠标接管灵敏度", "Pointer tolerance")) {
                    SetupSegments(label: tr("接管灵敏度", "Pointer tolerance"),
                                  options: [(PointerTolerance.sensitive, tr("灵敏","Sensitive")), (.standard, tr("标准","Standard")),
                                            (.assistive, tr("辅助","Assistive"))], selection: $state.pointerTolerance)
                        .frame(width: 275)
                }
            }
        }
    }

    @ViewBuilder var brainSection: some View {
        let isUnreachable: Bool = {
            if case .unreachable = state.status { return true }
            return false
        }()
        if state.edition == .openSource || isUnreachable || state.brainNote != nil {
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
                            .font(T.callout).foregroundStyle(P.ink2)
                    }
                    if isUnreachable {
                        Button(tr("重试", "Retry")) { state.connect() }
                            .buttonStyle(SeedPrimaryButton())
                    }
                }
                if let note = state.brainNote { PreferenceHint(note).textSelection(.enabled) }
                if state.edition == .openSource {
                    Toggle(tr("自动启动本机服务", "Start the local service automatically"), isOn: $state.autoStartBrain)
                        .help(tr("仅向本应用启动的本机服务提供选定密钥。", "Only the local service started by StarDive receives saved keys."))
                }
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
        guard name != RaixisAccount.providerName || state.testRun == nil else { return }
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
        if account == Bailian.key { return tr("千问", "Qwen (China)") }
        if account == OpenAICompatible.key { return tr("自定义 OpenAI 兼容（可选）", "Custom OpenAI-compatible (optional)") }
        return account == Doubao.realtimeKey ? AppState.recipientLabel(Disclosure.seedRealtimeRecipient) : account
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
            .first(where: { !$0.keyOptional && ($0.keyAccount.map(state.keyIsSaved) ?? false) }) {
            selectProvider(keyed.name)
            return
        }
        selectProvider(Doubao.name)
    }

    @ViewBuilder var models: some View {
        if RaixisAccount.isRaixisOnly(edition: state.edition) {
            VStack(alignment: .leading, spacing: 8) {
                PreferenceSectionHeader(title: tr("锐识账号与积分", "Raixis account & credits"), icon: "person.crop.circle")
                RaixisSignInCard(state: state)
            }
        } else {
            SeedCard(padding: 12) {
                PreferenceRow(tr("接入方式", "Connection")) {
                    SetupSegments(
                        label: tr("接入方式", "Connection"),
                        options: [
                            (false, tr("自有密钥 / 本地模型", "API key / Local model")),
                            (true, tr("锐识账号（可选）", "Raixis account (optional)")),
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
                    .frame(width: 332)
                    .disabled(state.testRun != nil)
                    .help(state.testRun == nil ? tr("选择接入方式", "Choose a connection")
                          : tr("请先停止本机录制，再切换接入方式。", "Stop local recording before switching connections."))
                }
            }
            if state.usesRaixis {
                VStack(alignment: .leading, spacing: 8) {
                    PreferenceSectionHeader(title: tr("锐识账号与积分", "Raixis account & credits"), icon: "person.crop.circle")
                    RaixisSignInCard(state: state)
                }
            } else {
                PreferenceGroup(qwenVoiceModel == nil ? tr("桌面模型", "Desktop model")
                                                      : tr("桌面与语音模型", "Desktop and voice models"), icon: "square.stack.3d.up") {
                    HStack(spacing: 12) {
                        SeedMark(size: 32)
                        VStack(alignment: .leading, spacing: 4) {
                            Text(currentProviderLabel)
                                .font(T.title)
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
                        .frame(width: 200)
                    }
                    if state.seedPlannerIssue != nil {
                        SeedCard(padding: 12, fill: P.warning, border: P.hold.opacity(0.32)) {
                            HStack(spacing: 12) {
                                Label(tr("Seed-Realtime 仅用于实时语音", "Seed-Realtime is for Live A/V"),
                                      systemImage: "exclamationmark.triangle.fill")
                                    .font(T.callout.weight(.medium))
                                    .foregroundStyle(P.hold)
                                Spacer(minLength: 8)
                                Button(tr("一键恢复", "Fix now")) {
                                    state.restoreSeedPlannerForLive()
                                    keyDraft = KeychainDraft()
                                    keyAccount = Doubao.realtimeKey
                                }
                                .buttonStyle(SeedPrimaryButton())
                                .disabled(state.listening || state.live || state.current != nil || state.status == .connecting)
                            }
                        }
                    } else if state.missingSeedVoiceKey {
                        SeedCard(padding: 12, fill: P.warning, border: P.hold.opacity(0.32)) {
                            HStack(spacing: 12) {
                                Label(tr("未配置语音密钥", "Missing voice key"),
                                      systemImage: "exclamationmark.triangle.fill")
                                    .font(T.callout.weight(.medium))
                                    .foregroundStyle(P.hold)
                                Spacer(minLength: 8)
                                Button(tr("去填写", "Add key")) {
                                    keyDraft = KeychainDraft()
                                    keyCheckPhase = .idle
                                    keyAccount = Doubao.realtimeKey
                                }
                                .buttonStyle(SeedSecondaryButton())
                            }
                        }
                    }
                    if state.provider == "Local" {
                        PreferenceRow(tr("服务地址", "Base URL")) {
                            PresetURLControl(
                                title: tr("本地模型服务地址", "Local server base URL"),
                                presets: ModelCatalog.localEndpointPresets,
                                value: $state.localModelBaseURL,
                                presetSelection: ModelCatalog.localPresetSelection,
                                placeholder: "http://127.0.0.1:11434/v1",
                                width: 324,
                                accessibilityHint: tr("选择常用本地模型服务地址，或填写自定义的 /v1 地址。", "Pick a local server preset or enter a custom /v1 URL.")
                            ) {
                                state.brainSettingsChanged()
                                if !preview {
                                    Task { @MainActor in await state.discoverLocalModels() }
                                }
                            }
                        }
                    } else if state.provider == OpenAICompatible.name {
                        PreferenceRow(tr("服务地址", "Base URL")) {
                            CustomBaseURLControl(state: state, provider: state.provider, width: 324) {
                                state.brainSettingsChanged()
                                if !preview {
                                    Task { @MainActor in await state.discoverCompatibleModels() }
                                }
                            }
                        }
                        PreferenceHint(tr("支持任意 OpenAI 兼容 /v1 接口（中转站、自建网关、vLLM、OneAPI 等）。API 密钥为可选。",
                                          "Works with any OpenAI-compatible /v1 endpoint (gateway, proxy, vLLM, etc.). API key is optional."))
                    } else if KeyCheck.defaultBaseURL(provider: state.provider) != nil {
                        PreferenceRow(tr("接口地址（可选）", "Base URL (optional)")) {
                            CustomBaseURLControl(state: state, provider: state.provider, width: 324) {
                                state.brainSettingsChanged()
                            }
                        }
                    }
                    PreferenceRow(tr("桌面模型 · 常规任务", "Desktop model · Regular tasks")) {
                        ModelSelectorControl(
                            state: state,
                            provider: state.provider,
                            width: 324,
                            onApply: { state.brainSettingsChanged() }
                        )
                    }
                    if let id = qwenVoiceModel {
                        PreferenceRow(state.usesSkydive ? tr("实时语音 · 多步任务", "Live voice · Multi-step tasks")
                                                        : tr("实时语音 · 标准", "Live voice · Standard")) {
                            Text(verbatim: id).font(T.mono)
                            Button(tr("语音设置", "Voice settings")) { state.settingsPane = .voice }
                                .buttonStyle(SeedActionLink()).fixedSize()
                        }
                    } else if !state.usesArk {
                        ModelPicksNote(provider: state.provider, model: state.model)
                    }
                }
                let activeSpec = BrainLaunch.provider(named: state.provider, edition: state.edition)
                if activeSpec.keyAccount != nil {
                    PreferenceGroup(activeSpec.keyOptional ? tr("API 密钥（可选）", "API key (optional)") : tr("API 密钥", "API keys"), icon: "key") {
                        apiKeysContent
                    }
                } else {
                    SeedCard(padding: 16) {
                        DisclosureGroup(tr("管理其他服务的 API 密钥（可选）", "Manage API keys for other providers (optional)"), isExpanded: $showOptionalKeys) {
                            VStack(alignment: .leading, spacing: 12) {
                                apiKeysContent
                            }
                            .padding(.top, 12)
                        }
                        .font(T.headline)
                        .foregroundStyle(P.ink)
                    }
                }
                if state.edition.supportsChatGPTPlan {
                    PreferenceGroup(tr("订阅账号", "Account"), icon: "person.crop.circle") { ChatGPTPlanRow(state: state) }
                }
            }
        }
    }

    @ViewBuilder private var apiKeysContent: some View {
        PreferenceRow(tr("密钥归属", "Key for")) {
            SeedSelect(
                tr("密钥", "Key"),
                selection: $keyAccount,
                options: BrainLaunch.keyAccounts(for: state.edition).map {
                    SeedSelectOption($0, title: keyAccountLabel($0), monospaced: $0 != Doubao.realtimeKey)
                },
                fallbackTitle: keyAccountLabel(keyAccount)
            )
            .frame(width: 244)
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
                    StatusTag(text: label,
                              color: verdict == .limited ? P.hold : P.success,
                              symbol: "checkmark",
                              pillFill: verdict == .limited ? P.warning : P.positive)
                } else if let discovery, case .failed(let verdict) = discovery.phase {
                    StatusTag(text: verdict == .refused ? tr("密钥被拒绝", "Key refused") : tr("验证未通过", "Check failed"),
                              color: P.danger, symbol: "exclamationmark.triangle.fill", pillFill: P.negative)
                } else {
                    StatusTag(text: tr("已存入钥匙串", "Saved in Keychain"),
                              color: P.success, symbol: "checkmark", pillFill: P.positive)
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
                if keyAccount == OpenAICompatible.key {
                    Button(tr("移除", "Remove")) {
                        KeychainStore.delete(account: keyAccount)
                        state.keyRemoved(account: keyAccount)
                        keyDraft = KeychainDraft()
                        keyCheckPhase = .idle
                    }
                }
            }
        } else {
            HStack(spacing: 8) {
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
            SeedCard(
                padding: 12,
                fill: verdict.saves ? P.positive : P.negative,
                border: (verdict.saves ? P.success : P.danger).opacity(0.32)
            ) {
                HStack(spacing: 12) {
                    Label(verdict.message, systemImage: verdict.saves ? "checkmark.circle.fill" : "exclamationmark.triangle.fill")
                        .font(T.callout.weight(.medium))
                        .foregroundStyle(verdict.saves ? P.success : P.danger)
                        .fixedSize(horizontal: false, vertical: true)
                    Spacer(minLength: 8)
                    if verdict == .unreachable && keyDraft.canSave {
                        Button(tr("不验证，直接保存", "Save without checking")) {
                            if keyDraft.save(using: { KeychainStore.save($0, account: keyAccount) }) {
                                state.keySaved(account: keyAccount)
                                keyCheckPhase = .done(.notVerified)
                            }
                        }
                        .buttonStyle(SeedSecondaryButton())
                    }
                }
            }
        }
        if keyDraft.saveFailed {
            SeedCard(padding: 12, fill: P.negative, border: P.danger.opacity(0.32)) {
                PreferenceHint(tr("保存失败，请重试。", "Could not save the key. Try again."), color: P.danger)
            }
        }
        if keyAccount == Doubao.key { ArkKeyHelp() }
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
                Text(tr("即可暂停聆听并停止任务", "to pause listening and stop tasks")).foregroundStyle(P.danger)
            }
        }
        .font(T.label)
        .accessibilityElement(children: .combine)
    }
}

struct PreferenceSectionHeader: View {
    let title: String
    let icon: String

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: icon)
                .font(.system(size: 12.5, weight: .semibold))
                .foregroundStyle(P.ink2)
                .frame(width: 16)
                .accessibilityHidden(true)
            SeedFormCaption(title)
        }
        .padding(.leading, 4)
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
        VStack(alignment: .leading, spacing: 8) {
            PreferenceSectionHeader(title: title, icon: icon)

            SeedCard(padding: 16) {
                VStack(alignment: .leading, spacing: 14) {
                    content
                }
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }
}

struct PreferenceRow<Content: View>: View {
    let title: String
    let content: Content
    init(_ title: String, @ViewBuilder content: () -> Content) { self.title = title; self.content = content() }
    var body: some View {
        HStack(spacing: 12) {
            Text(title).font(T.body).foregroundStyle(P.ink).fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 8)
            content
        }.frame(minHeight: 32).accessibilityElement(children: .contain)
    }
}

struct PreferenceHint: View {
    let text: String
    var color: Color
    init(_ text: String, color: Color = P.ink2) { self.text = text; self.color = color }
    var body: some View {
        Text(text)
            .font(T.callout)
            .lineSpacing(Theme.Leading.callout)
            .foregroundStyle(color)
            .fixedSize(horizontal: false, vertical: true)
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
            VStack(alignment: .leading, spacing: 4) {
                Text(title).font(T.body).foregroundStyle(P.ink)
                PreferenceHint(detail)
            }
        }.toggleStyle(SeedSwitch()).accessibilityLabel(title).accessibilityHint(detail)
    }
}
