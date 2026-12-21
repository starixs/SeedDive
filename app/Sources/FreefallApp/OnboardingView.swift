import AppKit
import FreefallClient
import FreefallCore
import SwiftUI

struct OnboardingView: View {
    @ObservedObject var state: AppState
    @StateObject var perms = PermissionsModel()
    @StateObject var mic = MicrophonePermission()
    @ViewState var flow: OnboardingFlow
    @ViewState var keyDraft = KeychainDraft()
    @ViewState var keyCheck: KeyCheckPhase = .idle
    @ViewState var manualOpen: Bool?
    @ViewState var showArkModel = false
    @ViewState var showAccounts = false
    @ViewState var lastOpenSourceProvider: String?
    @ViewState var apps: [String] = []
    @ViewState var openedPanes: Set<String> = []
    @ViewState var resettingPane: String?
    @ViewState var permissionResetNote: [String: String] = [:]
    @Environment(\.accessibilityReduceMotion) var reduceMotion
    @Environment(\.onboardingStatic) var isStatic
    @ScaledMetric(relativeTo: .largeTitle) var titleSize: CGFloat = 24
    /// Screenshots only: Accessibility, Screen Recording, Microphone as shown.
    var previewGrants: [Bool]?
    var finish: () -> Void

    static let size = CGSize(width: 852, height: 640)
    init(state: AppState, flow: OnboardingFlow = OnboardingFlow(), guide: GuidePhase = .idle,
         previewGrants: [Bool]? = nil, speechPreview: SpeechInstall? = nil, keyCheck: KeyCheckPhase = .idle,
         manualOpen: Bool? = nil, openedPanes: Set<String> = [], finish: @escaping () -> Void = {}) {
        self.state = state
        _flow = State(initialValue: flow.step > .share ? .walked(to: .share) : flow)
        _keyCheck = State(initialValue: keyCheck)
        _manualOpen = State(initialValue: manualOpen)
        _openedPanes = State(initialValue: openedPanes)
        self.previewGrants = previewGrants
        self.finish = finish
    }

    var facts: OnboardingFlow.Facts {
        OnboardingFlow.Facts(consentCovered: state.disclosureAccepted, permissionsGranted: grantedCount == 3)
    }

    var body: some View {
        ZStack {
            P.surface
            stepPage
        }
        .frame(width: Self.size.width)
        .frame(minHeight: Self.size.height, maxHeight: isStatic ? nil : Self.size.height)
        .ignoresSafeArea()
        .tint(P.accent)
        .onAppear {
            guard !isStatic else { return }
            perms.poll()
            mic.refresh()
            apps = SettingsView.appChoices(state.privateApp)
            if state.edition.supportsChatGPTPlan && flow.step == .share && state.useChatGPTPlan { state.checkChatGPTPlan() }
            remember(flow.step)
        }
        .onDisappear {
            perms.stopPolling()
        }
        .onChange(of: flow.step) { _, step in if !isStatic { remember(step) } }
        // Back from System Settings: pick up a switch turned on there and any newly opened apps.
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            guard !isStatic else { return }
            mic.refresh()
            perms.refresh()
            apps = SettingsView.appChoices(state.privateApp)
        }
    }

    /// A first run resumes here after a relaunch (Run onboarding again starts over).
    func remember(_ step: OnboardingStep) {
        if !state.onboarded { state.onboardingResumeStep = step.key }
    }

    var pageTransition: AnyTransition {
        reduceMotion ? .identity : .opacity
    }

    var pageAnimation: Animation {
        reduceMotion ? .linear(duration: 0) : .easeInOut(duration: 0.22)
    }

    // MARK: - Moves

    func move(_ change: (inout OnboardingFlow) -> Bool) {
        var f = flow
        guard change(&f) else { return }
        if f.finished { complete(); return }
        withAnimation(pageAnimation) { flow = f }
    }

    func primary() {
        guard primaryEnabled else { return }
        if flow.step == .share { state.acceptDisclosure() }
        move { $0.next(facts) }
    }

    func complete() {
        state.onboarded = true
        state.onboardingResumeStep = nil
        finish()
    }

    var primaryTitle: String {
        flow.step == .agent ? tr("继续", "Continue") : tr("同意并完成", "Agree and finish")
    }

    var modelReady: Bool {
        keyCheck != .checking && !keyDraft.canSave && hasKey
            && (!state.edition.supportsChatGPTPlan || !state.useChatGPTPlan || state.chatgptSignIn.usable)
    }

    var primaryEnabled: Bool {
        modelReady && (flow.step == .agent || state.captureMode != .app || state.sharedApp != nil)
    }

    var primaryHint: String {
        flow.step == .agent ? tr("选择共享范围和系统权限。", "Choose permissions and sharing.")
            : tr("确认共享内容和接收方，完成设置。", "Accept the sharing scope and recipients and close setup.")
    }

    // MARK: - Layout

    var stepPage: some View {
        VStack(spacing: 0) {
            setupToolbar
            Divider()
            VStack(spacing: 0) {
                Text(currentTab.titleForSetup)
                    .font(.system(size: titleSize, weight: .semibold))
                    .foregroundStyle(P.ink)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .obLabel(currentTab.titleForSetup)
                    .accessibilityAddTraits(.isHeader)
                    .padding(.vertical, 24)
                scrolling {
                    VStack(alignment: .leading, spacing: 16) {
                        if flow.step == .agent {
                            agentStep
                        } else {
                            shareStep
                            permissionsStep
                            if showPointingExample {
                                Divider()
                                pointingExample
                            }
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.bottom, 12)
                }
                .id(flow.step)
                .transition(pageTransition)
                Divider()
                footer.padding(.vertical, 18)
            }
            .frame(maxWidth: 664)
        }
    }

    @ViewBuilder func scrolling<C: View>(@ViewBuilder _ content: () -> C) -> some View {
        if isStatic {
            content().fixedSize(horizontal: false, vertical: true).frame(maxHeight: .infinity, alignment: .top)
        } else {
            ScrollView { content() }.frame(maxHeight: .infinity).scrollBounceBehavior(.basedOnSize)
        }
    }

    var currentTab: OnboardingTab { flow.step.tab ?? .permissions }

    var progressLabel: String {
        tr("第 \(currentTab.number) 步，共 2 步，\(currentTab.titleForSetup)", "\(flow.position): \(currentTab.titleForSetup)")
    }

    var footer: some View {
        HStack(spacing: 12) {
            if flow.canGoBack {
                Button { move { $0.back() } } label: {
                    Label(tr("返回", "Back"), systemImage: "chevron.left").labelStyle(.titleAndIcon)
                }
                .buttonStyle(SetupTextButton())
                .keyboardShortcut(.cancelAction)
                .obControl(tr("返回", "Back"), hint: tr("回到上一步，也可按 Esc。", "Goes to the previous step. Esc also goes back."))
            }
            Spacer()
            if let note = footerNote {
                Text(note).font(.system(.callout, weight: .medium)).foregroundStyle(P.ink2)
            }
            Button(action: primary) {
                HStack(spacing: 9) {
                    Text(primaryTitle)
                    Image(systemName: flow.step == .share ? "checkmark" : "arrow.right")
                        .font(.system(size: 12, weight: .semibold))
                }
            }
                .buttonStyle(SetupPrimaryButton(large: true))
                .keyboardShortcut(.defaultAction)
                .disabled(!primaryEnabled)
                .obControl(primaryTitle, hint: primaryHint + tr("也可以按回车键。", " Return also does this."))
        }
    }

    var footerNote: String? {
        if flow.step == .agent {
            if state.usesRaixis {
                switch state.raixisStatus {
                case .signedIn: return nil
                case .signingIn: return tr("请在浏览器中完成锐识账号登录", "Finish signing in to Raixis in your browser")
                default: return tr("请先登录锐识账号", "Sign in with Raixis first")
                }
            }
            if keyDraft.canSave { return tr("请先保存或清空密钥", "Save or clear the key first") }
            if state.edition.supportsChatGPTPlan && state.useChatGPTPlan && !state.chatgptSignIn.usable {
                return tr("请先登录 ChatGPT", "Sign in to ChatGPT first")
            }
            return hasKey ? nil : tr("请保存密钥，或选择其他模型", "Save a key or choose another model")
        }
        if !modelReady {
            return state.usesRaixis
                ? tr("请返回登录锐识账号", "Go back to sign in with Raixis")
                : tr("请返回检查模型和密钥", "Go back to check your model and key")
        }
        if !primaryEnabled { return tr("请先选择共享应用", "Choose an app to share") }
        if state.usesDoubaoLive && !state.voiceKeptLocal && !state.voiceStaysLocal && grantedCount == 3 {
            if let key = state.workingOpenShortcut {
                return tr("按 \(key.display) 唤起小岛，直接说话。", "Press \(key.display) to start talking.")
            }
            return tr("点菜单栏的 StarDive 即可开始说话。", "Click StarDive in the menu bar to start talking.")
        }
        if showPointingExample { return nil }
        if let issue = state.shortcutNote { return issue }
        if state.provider == "Demo" { return tr("离线演示只展示计划", "Offline demo only previews a plan") }
        if micGranted && (!axGranted || !screenGranted) { return nil }
        return talkHint
    }

    @ViewBuilder var shareStep: some View {
        VStack(alignment: .leading, spacing: 10) {
            HStack(spacing: 12) {
                Text(tr("共享", "Share")).font(.system(.callout, weight: .semibold)).foregroundStyle(P.ink2)
                SetupSegments(label: tr("共享", "Share"), options: [(CaptureMode.screen, tr("整个屏幕", "Whole screen")), (CaptureMode.app, tr("仅一个应用", "Private mode: one app"))],
                           selection: $state.captureMode)
            }
            if state.captureMode == .app {
                privateAppRow
            }
            // The disclosure itself, word for word (Disclosure.firstRun).
            Text(state.disclosureText)
                .font(T.body).lineSpacing(4).foregroundStyle(P.ink)
                .fixedSize(horizontal: false, vertical: true)
                .textSelection(.enabled)
                .obLabel(state.disclosureText)
            if let new = state.disclosureNewLine {
                Label(new, systemImage: "exclamationmark.circle.fill")
                    .font(.system(.body, weight: .semibold)).foregroundStyle(P.ink)
            }
        }
    }

    var privateAppRow: some View {
        HStack(spacing: 8) {
            Text(tr("共享应用", "App to share")).font(.system(.callout, weight: .semibold)).foregroundStyle(P.ink2)
            Group {
                if isStatic {
                    SetupField(text: state.privateApp.isEmpty ? tr("选择应用", "Pick an app") : state.privateApp, placeholder: state.privateApp.isEmpty,
                                menu: true).frame(width: 220)
                } else {
                    Picker(tr("共享应用", "App to share"), selection: $state.privateApp) {
                        Text(tr("选择应用", "Pick an app")).tag("")
                        ForEach(apps, id: \.self) { Text($0).tag($0) }
                    }
                    .seedPicker(tr("共享应用", "Shared app"), value: state.privateApp.isEmpty ? tr("选择应用", "Pick an app") : state.privateApp).frame(width: 220)
                }
            }
            .obControl(tr("选择仅共享的应用", "App to share in Private mode"), hint: tr("仅发送这个应用的窗口，其他内容遮黑。", "Only this app's windows are sent. The rest is blacked out."))
            if !isStatic {
                Button {
                    apps = SettingsView.appChoices(state.privateApp)
                } label: {
                    Image(systemName: "arrow.clockwise").font(.system(size: 12, weight: .medium))
                }
                .buttonStyle(SeedIconButton(size: 28))
                .accessibilityLabel(tr("刷新应用列表", "Refresh running apps"))
                .help(tr("刷新正在运行的应用列表", "Refresh running apps"))
            }
        }
    }

    // MARK: - 2. Permissions

    var axGranted: Bool { previewGrants?[0] ?? perms.accessibility }
    var screenGranted: Bool { previewGrants?[1] ?? perms.screen }
    var micGranted: Bool { previewGrants?[2] ?? (mic.status == .authorized) }
    var grants: [Bool] { [axGranted, screenGranted, micGranted] }
    var grantedCount: Int { grants.filter { $0 }.count }

    struct PermissionInfo {
        let icon, name, why, pane: String
    }

    static var permissionInfo: [PermissionInfo] {
        [
            PermissionInfo(icon: "hand.tap.fill", name: ControlPermission.displayName(),
                           why: tr("点击控件与输入文字", "Click controls and type"), pane: "Privacy_Accessibility"),
            PermissionInfo(icon: "rectangle.dashed.badge.record", name: tr("屏幕录制", "Screen Recording"),
                           why: tr("查看共享画面，重启后会回到这一步", "See the screen; setup resumes here after relaunch"), pane: "Privacy_ScreenCapture"),
            PermissionInfo(icon: "mic.fill", name: tr("麦克风", "Microphone"),
                           why: tr("按住说话与连续语音", "Hold to talk and live voice"), pane: "Privacy_Microphone"),
        ]
    }

    @ViewBuilder var permissionsStep: some View {
        let focus = PermissionFocus.rows(grants)
        let info = Self.permissionInfo
        VStack(spacing: 8) {
            ForEach(0..<3, id: \.self) { i in
                if i > 0 { Divider() }
                if focus[i] == .done {
                    permissionDone(info[i])
                } else {
                    permissionRow(i, info[i], current: focus[i] == .current)
                }
            }
        }
        if !axGranted || !screenGranted {
            Text(tr("看屏需要\(ControlPermission.chineseName())和屏幕录制权限，可稍后在设置中开启。",
                    "StarDive needs \(ControlPermission.name()) and Screen Recording to see your screen. You can allow both later in Settings."))
                .font(.callout).foregroundStyle(P.ink2).padding(.top, 12).fixedSize(horizontal: false, vertical: true)
        }
    }

    /// An allowed permission, folded to one line.
    func permissionDone(_ p: PermissionInfo) -> some View {
        HStack(spacing: 12) {
            Image(systemName: p.icon).font(.system(size: 14, weight: .semibold)).foregroundStyle(P.ink2)
                .frame(width: 28).accessibilityHidden(true)
            Text(p.name).font(.system(.body, weight: .semibold)).foregroundStyle(P.ink)
            Spacer()
            SetupStatus(on: true, onText: tr("已授权", "Allowed"))
        }
        .padding(.vertical, 6)
        .accessibilityElement(children: .ignore)
        .obLabel(tr("\(p.name)，已授权", "\(p.name): allowed"))
    }

    func permissionRow(_ i: Int, _ p: PermissionInfo, current: Bool) -> some View {
        let isMic = i == 2
        let button = isMic && mic.status == .notDetermined ? tr("允许", "Allow") : tr("打开设置", "Open Settings")
        let canRecover = !isMic && openedPanes.contains(p.pane)
        return VStack(alignment: .leading, spacing: 6) {
            HStack(spacing: 12) {
                Image(systemName: p.icon).font(.system(size: 17, weight: .semibold)).foregroundStyle(P.ink)
                    .frame(width: 28, height: 36)
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 3) {
                    Text(p.name).font(.system(size: 14, weight: .semibold)).foregroundStyle(P.ink)
                    Text(p.why).font(.callout).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
                    if isMic, let note = micNote { Text(note).font(.system(.callout, weight: .semibold)).foregroundStyle(P.ink) }
                    if i == 0, let note = ControlPermission.displayNote() {
                        Text(note).font(.callout).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
                    }
                }
                .accessibilityElement(children: .combine)
                Spacer(minLength: 8)
                SetupStatus(on: false, onText: tr("已授权", "Allowed"), offText: current ? tr("下一项", "Next") : tr("未开启", "Not yet"))
                    .accessibilityElement(children: .ignore)
                    .obLabel(tr("\(p.name)，未授权", "\(p.name): not allowed yet"))
                Button(button) {
                    openedPanes.insert(p.pane)
                    if isMic {
                        Task { await mic.resolve { PermissionsModel.open(p.pane) } }
                    } else {
                        PermissionsModel.open(p.pane)
                    }
                }
                .buttonStyle(SeedSecondaryButton())
                .disabled(isMic && mic.requesting)
                .obControl(isMic && mic.status == .notDetermined ? tr("允许\(p.name)", "Allow \(p.name)") : tr("打开\(p.name)系统设置", "Open System Settings for \(p.name)"),
                           hint: isMic && mic.status == .notDetermined ? tr("系统将询问是否允许。", "macOS asks you once") : tr("在隐私与安全性中的\(p.name)页面允许 StarDive。", "Opens Privacy & Security > \(p.name). Turn on StarDive there."))
            }
            if canRecover, let kind = PermissionKind(settingsPane: p.pane) {
                HStack(spacing: 12) {
                    Text(tr("已打开但仍未生效？", "Already turned on?")).font(.caption).foregroundStyle(P.ink2)
                    Button(resettingPane == p.pane ? tr("正在重置…", "Resetting…") : tr("重置旧权限并重开", "Reset stale permission")) {
                        resetOnboardingPermission(kind, pane: p.pane, name: p.name)
                    }
                    .buttonStyle(SeedActionLink())
                    .disabled(resettingPane != nil)
                    .obControl(tr("重置\(p.name)旧权限", "Reset stale \(p.name) permission"),
                               hint: tr("清除 StarDive 的旧权限记录并重新打开系统设置。", "Clears stale StarDive entries and reopens System Settings."))

                    Button(tr("显示应用位置", "Reveal app")) {
                        PermissionActions.revealAppInFinder()
                    }
                    .buttonStyle(SeedActionLink(color: P.ink2))
                    .obControl(tr("在访达中显示 StarDive", "Reveal StarDive in Finder"),
                               hint: tr("打开访达并定位当前运行的 StarDive 应用。", "Opens Finder with the running StarDive app selected."))
                }
                .padding(.leading, 40)
            }
            if let note = permissionResetNote[p.pane] {
                Text(note).font(.caption).foregroundStyle(P.ink2).padding(.leading, 40)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(.vertical, 6)
    }

    func resetOnboardingPermission(_ kind: PermissionKind, pane: String, name: String) {
        guard resettingPane == nil else { return }
        resettingPane = pane
        permissionResetNote[pane] = nil
        PermissionActions.resetPermissions([kind], reopenPane: pane) { outcome in
            resettingPane = nil
            perms.refresh()
            switch outcome {
            case .succeeded:
                permissionResetNote[pane] = tr(
                    "已清除旧记录并重新打开「\(name)」，请在列表中打开 StarDive 开关。",
                    "Cleared the stale entry and reopened \(name). Turn on StarDive in the list."
                )
            case .cancelled:
                permissionResetNote[pane] = tr("已取消重置。", "Reset cancelled.")
            case .invalidBundleID, .failed:
                permissionResetNote[pane] = tr(
                    "未能自动重置，请点「显示应用位置」，在系统设置中用减号移除旧条目后重新拖入。",
                    "Could not reset automatically. Reveal the app, remove the old entry with -, and add this copy."
                )
            }
        }
    }

    var micNote: String? {
        switch mic.status {
        case .denied: return tr("请在系统设置的「隐私与安全性 → 麦克风」中允许 StarDive。", "Turn on StarDive in Privacy & Security > Microphone.")
        case .restricted: return tr("这台 Mac 限制了麦克风访问。", "Your Mac restricts microphone access.")
        default: return nil
        }
    }

}

/// Retained for callers that construct older offline previews.
enum GuidePhase: Int, CaseIterable {
    case idle, asked, clickField, typing, pressSearch, done
}

// MARK: - Environment

private struct OnboardingStaticKey: EnvironmentKey { static let defaultValue = false }

extension EnvironmentValues {
    /// True while rendering onboarding to PNG: AppKit-backed controls are
    /// drawn as lookalikes, which ImageRenderer can draw.
    var onboardingStatic: Bool {
        get { self[OnboardingStaticKey.self] }
        set { self[OnboardingStaticKey.self] = newValue }
    }
}

/// A text field or menu drawn in SwiftUI (PNG renderer only).
struct SetupField: View {
    let text: String
    var placeholder = false
    var mono = false
    var menu = false
    var body: some View {
        HStack {
            Text(text).font(mono ? .system(.body, design: .monospaced) : .body)
                .foregroundStyle(placeholder ? P.ink2 : P.ink).lineLimit(1)
            Spacer(minLength: 4)
            if menu { Image(systemName: "chevron.up.chevron.down").font(.system(size: 10, weight: .semibold)).foregroundStyle(P.ink2) }
        }
        .padding(.horizontal, 11).frame(height: 34)
        .background(RoundedRectangle(cornerRadius: 8).fill(P.surface))
        .overlay(RoundedRectangle(cornerRadius: 8).stroke(P.hairlineStrong, lineWidth: 0.8))
    }
}
