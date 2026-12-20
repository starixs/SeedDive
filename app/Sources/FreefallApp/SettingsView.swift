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
        var title: String {
            switch self {
            case .general: return tr("通用", rawValue)
            case .models: return tr("模型与服务", rawValue)
            case .voice: return tr("语音", rawValue)
            case .safety: return tr("安全", rawValue)
            case .shortcuts: return tr("快捷键", rawValue)
            case .privacy: return tr("隐私与共享", rawValue)
            case .about: return tr("关于", rawValue)
            }
        }
        var icon: String {
            switch self {
            case .general: return "slider.horizontal.3"
            case .models: return "square.stack.3d.up"
            case .voice: return "waveform"
            case .safety: return "shield.lefthalf.filled"
            case .shortcuts: return "command"
            case .privacy: return "lock"
            case .about: return "info.circle"
            }
        }
        var note: String {
            switch self {
            case .general: return tr("调整桌面助手的工作方式。", "Choose how SeedDive works on your desktop.")
            case .models: return tr("配置规划模型、密钥和本机服务。", "Manage models, credentials and the local service.")
            case .voice: return tr("选择收音设备、转写方式和朗读声音。", "Set up audio input, transcription and spoken replies.")
            case .safety: return tr("决定哪些操作需要你确认，以及如何接管。", "Choose when to confirm and how to take over.")
            case .shortcuts: return tr("在任何应用中说话、发出指令或停止。", "Talk, open the command box or stop from any app.")
            case .privacy: return tr("管理共享对象、系统授权和本机记忆。", "Review what is shared, stored and allowed.")
            case .about: return tr("版本信息、许可与故障诊断。", "Version, licenses and troubleshooting.")
            }
        }
    }

    @ObservedObject var state: AppState
    @Environment(\.onboardingStatic) var preview
    @StateObject var mic = MicrophonePermission()
    @StateObject var appNotes = AppNotesModel()
    @ViewState var reportNote: String?
    @ViewState var noteApp = ""
    @ViewState var noteText = ""
    @ViewState var removeNotesApp: String?
    @ViewState var keyDraft = KeychainDraft()
    @ViewState var keyAccount = Doubao.key
    @ViewState var microphoneList: [AudioInputDevice] = []
    @ViewState var launchAtLogin = false
    @ViewState var launchNote: String?
    @ViewState var memoryContents = MemoryStore.Contents()
    @ViewState var pendingLanguage: SeedLanguage.Choice?
    @ViewState var hover: Pane?
    @ViewState var apps: [String] = []
    var selected: Pane { state.settingsPane ?? .general }

    var body: some View {
        HStack(spacing: 0) {
            sidebar.frame(width: 195)
            Rectangle().fill(P.hairline).frame(width: 1)
            VStack(alignment: .leading, spacing: 0) {
                HStack {
                    VStack(alignment: .leading, spacing: 5) {
                        Text(selected.title).font(.system(size: 24, weight: .semibold))
                            .accessibilityAddTraits(.isHeader)
                        Text(selected.note).font(T.callout).foregroundStyle(P.ink2)
                    }
                    Spacer()
                    if selected == .safety || selected == .shortcuts {
                        HStack(spacing: 6) {
                            SeedKeycap(text: "Esc"); SeedKeycap(text: "Esc")
                            Text(tr("停止", "Stop")).font(T.label).foregroundStyle(P.danger)
                        }
                    }
                }.padding(.top, 32).padding(.bottom, 20).padding(.horizontal, 26)
                ScrollView {
                    VStack(alignment: .leading, spacing: 15) {
                        switch selected {
                        case .general: general
                        case .models: models
                        case .safety: safetySection
                        case .privacy: privacy
                        case .shortcuts: shortcuts
                        case .voice: voice
                        case .about: about
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 26).padding(.bottom, 26)
                }
                .id(selected)
                .scrollBounceBehavior(.basedOnSize)
            }.frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
        }
        .frame(width: 862, height: 622)
        .font(T.body).foregroundStyle(P.ink).background(P.surfaceSunken)
        .tint(P.brand).buttonStyle(SeedSecondaryButton()).toggleStyle(SeedSwitch())
        .ignoresSafeArea()
        .onAppear { syncKeyAccount() }
        .onChange(of: state.provider) { _, _ in syncKeyAccount() }
    }

    private var sidebar: some View {
        VStack(alignment: .leading, spacing: 6) {
            SeedWordmark(size: 19).padding(.top, 42).padding(.leading, 9).padding(.bottom, 18)
            ForEach([Pane.general, .models, .voice, .safety, .shortcuts, .privacy, .about], id: \.self) { item in
                if item == .about { Rectangle().fill(P.hairline).frame(height: 1).padding(.vertical, 8) }
                let current = item == selected
                Button { state.settingsPane = item } label: {
                    HStack(spacing: 12) {
                        Image(systemName: item.icon).font(.system(size: 14, weight: .medium)).frame(width: 18)
                        Text(item.title).font(.system(size: 13.5, weight: current ? .semibold : .regular))
                        Spacer()
                        if current { Circle().fill(P.accent).frame(width: 5, height: 5) }
                    }
                    .padding(.horizontal, 13).frame(height: 38)
                    .foregroundStyle(current ? P.accent : P.ink2)
                    .background(current ? P.tint : hover == item ? P.quiet : .clear, in: RoundedRectangle(cornerRadius: 10))
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain).accessibilityLabel(item.title)
                .accessibilityAddTraits(current ? .isSelected : [])
                .onHover { hover = $0 ? item : nil }
            }
            Spacer()
            VStack(alignment: .leading, spacing: 7) {
                Text(state.usesArk ? tr("豆包 Seed", "Doubao Seed") : state.provider == "Local" ? tr("本地模型", "Local") : state.provider)
                    .font(T.headline).lineLimit(1)
                statusDot
            }
            .padding(.horizontal, 12).padding(.bottom, 24)
        }.padding(.horizontal, 13).frame(maxWidth: .infinity, maxHeight: .infinity).background(P.surface)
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
            PreferenceHint(tr("下次打开 SeedDive 时生效。不会更改语音识别语言或模型设置。",
                              "Applies at next launch. Your spoken language and model settings stay as they are."))
        }
        PreferenceGroup(tr("桌面指示器", "Desktop pointer"), icon: "scope") {
            Toggle(tr("显示 SeedDive 指针", "Show the SeedDive pointer"), isOn: $state.showBuddy)
            Toggle(tr("空闲时跟随鼠标", "Follow the cursor when idle"), isOn: $state.followCursor)
            PreferenceRow(tr("移动速度", "Pointer speed")) {
                SetupSegments(label: tr("移动速度", "Pointer speed"),
                              options: [(Theme.Buddy.Speed.slow, tr("慢", "Slow")), (.normal, tr("标准", "Normal")), (.fast, tr("快", "Fast"))],
                              selection: $state.cursorSpeed).frame(width: 246)
            }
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
        safetySection
        brainSection
        PreferenceGroup(tr("首次设置", "Setup"), icon: "rectangle.on.rectangle") {
            PreferenceRow(tr("设置向导", "Onboarding")) {
                Button(tr("重新打开", "Run again")) { state.runOnboarding() }
                    .accessibilityHint(tr("保留原有设置和授权。", "Your settings and consent stay."))
            }
        }
    }

    var safetySection: some View {
        Group {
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
                PreferenceHint(tr("时间到后自动拒绝。鼠标悬停在确认条上时暂停倒计时。", "Time out to decline. Hover over the confirmation to pause its timer."))
            }
            PreferenceGroup(tr("接管与停止", "Take over and stop"), icon: "hand.raised") {
                PreferenceSwitch(tr("允许前台控制", "Allow Drive mode"),
                                 tr("此模式会操作真实键盘和鼠标。授权后仍需手动切换模式。", "Drive uses the real mouse and keyboard. Select it separately after allowing it."),
                                 $state.driveConsent)
                PreferenceRow(tr("紧急停止", "Stop everything")) {
                    SeedKeycap(text: "Esc"); SeedKeycap(text: "Esc")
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
                TextField("ws://127.0.0.1:8765/v1/session", text: $state.brainURL).font(T.mono)
                    .modifier(SeedField()).frame(width: 271).onSubmit { state.connect() }
                if case .unreachable = state.status { Button(tr("重试","Retry")) { state.connect() } }
            }
            if let note = state.brainNote { PreferenceHint(note).textSelection(.enabled) }
            PreferenceSwitch(tr("自动启动本机服务", "Start the local service automatically"),
                             tr("仅向本应用启动的本机服务提供选定的密钥。自行启动的服务需单独配置。",
                                "Only the local service started by this app receives the selected keys. Other services need their own credentials."),
                             $state.autoStartBrain)
            if selected == .general {
                PreferenceRow(tr("模型与密钥", "Model and API keys")) {
                    Button(tr("打开模型设置", "Model settings")) { state.settingsPane = .models }
                }
            }
        }
    }

    private func syncKeyAccount() {
        let key = BrainLaunch.provider(named: state.provider).keyAccount ?? Doubao.key
        if key != keyAccount { keyDraft = KeychainDraft(); keyAccount = key }
    }
    private func selectProvider(_ name: String) {
        guard state.provider != name else { return }
        state.providerPickedForMe = false
        state.provider = name
        state.model = ModelChoice.preselectedModel(provider: name)
        if name == Doubao.name && state.defaults.object(forKey: "doubaoLive") == nil { state.doubaoLive = true }
        syncKeyAccount()
        state.brainSettingsChanged()
    }

    @ViewBuilder var models: some View {
        PreferenceGroup(tr("当前模型", "Current model"), icon: "square.stack.3d.up") {
            HStack(spacing: 13) {
                SeedMark(size: 33)
                VStack(alignment: .leading, spacing: 4) {
                    Text(state.usesArk ? tr("豆包 Seed", "Doubao Seed") : state.provider == "Local" ? tr("本地模型", "Local") : state.provider)
                        .font(.system(size: 16, weight: .semibold))
                    Text(state.recipientNames.isEmpty ? tr("仅本机处理", "On this Mac") : state.recipientNames)
                        .font(T.callout).foregroundStyle(P.ink2).lineLimit(2)
                }
                Spacer()
                Picker(tr("选择服务商", "Provider"), selection: Binding(get: { state.provider }, set: selectProvider)) {
                    ForEach(BrainLaunch.providers.sorted { $0.vendor == "ark" && $1.vendor != "ark" }, id: \.name) { item in
                        Text(item.vendor == "ark" ? tr("豆包 Seed","Doubao Seed") : item.name == "Local" ? tr("本地模型 (Ollama)", "Local (Ollama)") : item.name).tag(item.name)
                    }
                }.seedPicker(tr("选择服务商", "Provider"), value: state.usesArk ? tr("豆包 Seed", "Doubao Seed") : state.provider == "Local" ? tr("本地模型 (Ollama)", "Local (Ollama)") : state.provider)
                    .frame(width: 180)
            }
            PreferenceRow(tr("模型 ID", "Model ID")) {
                TextField(tr("使用默认模型", "Default model"), text: $state.model)
                    .modifier(SeedField()).frame(width: 326)
                    .onSubmit { state.brainSettingsChanged() }
                Button(tr("应用", "Apply")) { state.brainSettingsChanged() }
            }
            if state.provider == "Local" {
                PreferenceRow(tr("服务地址", "Base URL")) {
                    TextField("http://127.0.0.1:11434/v1", text: $state.localModelBaseURL).font(T.mono)
                        .modifier(SeedField()).frame(width: 326)
                        .onSubmit { state.brainSettingsChanged() }
                    Button(tr("应用", "Apply")) { state.brainSettingsChanged() }
                }
                PreferenceHint(tr("留空默认连接本机 Ollama（http://127.0.0.1:11434/v1）。也可填写本机 llama-server、LM Studio 或 vLLM 的 /v1 地址。",
                                  "Defaults to Ollama at http://127.0.0.1:11434/v1. You can also enter a local llama-server, LM Studio or vLLM /v1 endpoint."))
            }
            if state.usesArk {
                PreferenceHint(tr("默认使用 Seed 2.2 Turbo；自定义火山方舟推理接入点（ep-*）同样可用于规划与豆包连续语音。", "Seed 2.2 Turbo and Ark endpoints (ep-*) support planning and Doubao voice clips."))
            } else { ModelPicksNote(provider: state.provider, model: state.model) }
        }
        PreferenceGroup(tr("API 密钥", "API keys"), icon: "key") {
            PreferenceRow(tr("钥匙串项目", "Keychain account")) {
                Picker(tr("密钥", "Key"), selection: $keyAccount) {
                    ForEach(BrainLaunch.keyAccounts, id: \.self) { Text($0).font(T.mono).tag($0) }
                }
                .seedPicker(tr("密钥", "Key"), value: keyAccount, monospaced: true).frame(width: 242)
                .onChange(of: keyAccount) { _, _ in keyDraft = KeychainDraft() }
            }
            if state.keyIsSaved(keyAccount) && !keyDraft.replacing {
                HStack {
                    StatusTag(text: tr("已存入本机钥匙串","Saved in Keychain"),color: P.success,symbol: "checkmark")
                    Spacer()
                    Button(tr("更换密钥", "Replace")) { keyDraft.beginReplacement() }
                }
            } else {
                HStack(spacing: 9) {
                    SecureField(tr("粘贴密钥", "Paste an API key"), text: $keyDraft.value).modifier(SeedField())
                    Button(tr("保存", "Save")) {
                        if keyDraft.save(using: { KeychainStore.save($0, account: keyAccount) }) { state.keySaved(account: keyAccount) }
                    }.buttonStyle(SeedPrimaryButton()).disabled(!keyDraft.canSave)
                }
            }
            if keyDraft.saveFailed { PreferenceHint(tr("保存失败，请重试。", "Could not save the key. Try again."), color: P.danger) }
            if keyAccount == Doubao.key { ArkKeyHelp() }
            PreferenceHint(tr("更换模型或密钥会重启本机服务。密钥不写入项目文件，外接服务不会从本应用取得密钥。",
                              "Changing the model or key restarts the local service. Keys stay out of project files and are never sent to an external service process."))
        }
        PreferenceGroup(tr("订阅账号", "Account"), icon: "person.crop.circle") { ChatGPTPlanRow(state: state) }
        brainSection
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
        VStack(alignment: .leading, spacing: 15) {
            HStack(spacing: 9) {
                Image(systemName: icon).font(.system(size: 14, weight: .medium)).foregroundStyle(P.accent)
                    .frame(width: 21).accessibilityHidden(true)
                SeedFormCaption(title)
            }.accessibilityElement(children: .combine)
            Rectangle().fill(P.hairline).frame(height: 0.8).accessibilityHidden(true)
            content
        }
        .frame(maxWidth: .infinity, alignment: .leading).padding(18).seedSurface()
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
