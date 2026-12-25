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
    @ViewState var showAccounts = false
    @ViewState var showPointingTip = false
    @ViewState var lastOpenSourceProvider: String?
    @ViewState var apps: [String] = []
    @ViewState var openedPanes: Set<String> = []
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
            perms.poll(state)
            mic.refresh()
            apps = SettingsView.appChoices(state.privateApp)
            if state.edition.supportsChatGPTPlan && flow.step == .share && state.useChatGPTPlan { state.checkChatGPTPlan() }
            remember(flow.step)
        }
        .onDisappear {
            perms.stopPolling()
        }
        .onChange(of: flow.step) { _, step in if !isStatic { remember(step) } }
        .onChange(of: perms.grants?.microphone) { _, _ in
            guard !isStatic else { return }
            mic.refresh()
        }
        .onChange(of: grantedCount) { _, count in
            guard !isStatic, count == 3 else { return }
            state.clearPersistedPermissionFlowResume()
        }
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
        state.dismissPermissionGuide()
        state.clearPermissionFlowResume()
        state.onboarded = true
        state.onboardingResumeStep = nil
        finish()
    }

    private var isOfficial: Bool { RaixisAccount.isRaixisOnly(edition: state.edition) }

    var primaryTitle: String {
        if flow.step == .agent { return tr("继续", "Continue") }
        return isOfficial ? tr("开始使用", "Start using StarDive") : tr("同意并完成", "Agree and finish")
    }

    var modelReady: Bool {
        let compatibleReady = state.provider != OpenAICompatible.name
            || (state.configuredCustomBaseURL(forVendor: OpenAICompatible.vendor) != nil
                && !state.model.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
        return keyCheck != .checking && !keyDraft.canSave && hasKey
            && compatibleReady
            && state.customBaseURLIssue(for: state.provider) == nil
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
            SeedInsetDivider()
            VStack(spacing: 0) {
                let pageHeading = currentTab.titleForSetup(edition: state.edition)
                Text(pageHeading)
                    .font(.system(size: titleSize, weight: .semibold))
                    .tracking(-0.3)
                    .foregroundStyle(P.ink)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .obLabel(pageHeading)
                    .accessibilityAddTraits(.isHeader)
                    .padding(.top, 28)
                    .padding(.bottom, 20)
                scrolling {
                    VStack(alignment: .leading, spacing: 20) {
                        if flow.step == .agent {
                            agentStep
                        } else if isOfficial {
                            permissionsStep
                            shareStep
                        } else {
                            shareStep
                            permissionsStep
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.bottom, 16)
                }
                .id(flow.step)
                .transition(pageTransition)
                if !(isOfficial && flow.step == .agent && !state.raixisStatus.isSignedIn) {
                    SeedInsetDivider()
                    footer.padding(.vertical, 16)
                }
            }
            .frame(maxWidth: 640)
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
        let heading = currentTab.titleForSetup(edition: state.edition)
        return tr("第 \(currentTab.number) 步，共 2 步，\(heading)", "\(flow.position): \(heading)")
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
                Text(note).font(T.callout).foregroundStyle(P.ink2)
            } else if flow.step == .share && showPointingExample {
                Button {
                    guard !isStatic else { return }
                    showPointingTip.toggle()
                } label: {
                    HStack(spacing: 4) {
                        Image(systemName: "scope").font(.system(size: 11.5, weight: .medium))
                        Text(tr("指向提问技巧…", "Point-and-ask tip…"))
                    }
                }
                .buttonStyle(SetupTextButton())
                .obControl(tr("指向提问技巧", "Point-and-ask tip"),
                           hint: tr("查看如何在指导模式下指两处对比提问。", "See how to point to two places in Guide mode."))
                .popover(isPresented: $showPointingTip, arrowEdge: .top) {
                    pointingExample
                        .padding(16)
                        .frame(width: 380, alignment: .leading)
                        .background(P.elevated)
                }
            }
            let promotePrimary = flow.step == .agent || grantedCount == 3
            if promotePrimary {
                Button(action: primary) {
                    HStack(spacing: 8) {
                        Text(primaryTitle)
                        Image(systemName: flow.step == .share ? "checkmark" : "arrow.right")
                            .font(.system(size: 12, weight: .semibold))
                    }
                }
                .buttonStyle(SetupPrimaryButton(large: true))
                .keyboardShortcut(.defaultAction)
                .disabled(!primaryEnabled)
                .obControl(primaryTitle, hint: primaryHint + tr("也可以按回车键。", " Return also does this."))
            } else {
                Button(action: primary) {
                    HStack(spacing: 8) {
                        Text(primaryTitle)
                        Image(systemName: "checkmark")
                            .font(.system(size: 12, weight: .semibold))
                    }
                }
                .buttonStyle(SeedDarkButton(large: true))
                .keyboardShortcut(.defaultAction)
                .disabled(!primaryEnabled)
                .obControl(primaryTitle, hint: primaryHint + tr("也可以按回车键。", " Return also does this."))
            }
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
        if showPointingExample { return nil }
        if (state.usesDoubaoLive || state.hostedSkydive) && state.automaticIslandVoice && grantedCount == 3 {
            if let key = state.workingPrimaryVoiceShortcut {
                return tr("按 \(key.display) 唤醒并开麦，直接说话。", "Press \(key.display) to wake and start talking.")
            }
            return tr("点菜单栏的 StarDive 即可开始说话。", "Click StarDive in the menu bar to start talking.")
        }
        if let issue = state.shortcutNote { return issue }
        if state.provider == "Demo" { return tr("离线演示只展示计划", "Offline demo only previews a plan") }
        if micGranted && (!axGranted || !screenGranted) { return nil }
        return talkHint
    }

    @ViewBuilder var shareStep: some View {
        SeedCard(padding: 16) {
            VStack(alignment: .leading, spacing: 12) {
                HStack(spacing: 12) {
                    Text(tr("共享范围", "Sharing scope"))
                        .font(T.headline)
                        .foregroundStyle(P.ink)
                    Spacer(minLength: 12)
                    SetupSegments(
                        label: tr("共享", "Share"),
                        options: [
                            (CaptureMode.screen, tr("整个屏幕", "Whole screen")),
                            (CaptureMode.app, tr("仅一个应用", "Private mode: one app")),
                        ],
                        selection: $state.captureMode
                    )
                    .frame(width: SeedLanguage.chinese ? 248 : 320)
                }
                if state.captureMode == .app {
                    privateAppRow
                }
                SeedInsetDivider()
                // The disclosure itself, word for word (Disclosure.firstRun).
                Text(state.disclosureText)
                    .font(T.callout)
                    .lineSpacing(Theme.Leading.callout)
                    .foregroundStyle(P.ink2)
                    .frame(maxWidth: 540, alignment: .leading)
                    .fixedSize(horizontal: false, vertical: true)
                    .textSelection(.enabled)
                    .obLabel(state.disclosureText)
                if let new = state.disclosureNewLine {
                    Label(new, systemImage: "exclamationmark.circle.fill")
                        .font(T.callout.weight(.semibold))
                        .foregroundStyle(P.hold)
                }
            }
        }
    }

    var privateAppRow: some View {
        HStack(spacing: 8) {
            Text(tr("共享应用", "App to share"))
                .font(T.callout.weight(.medium))
                .foregroundStyle(P.ink2)
            if state.sharedApp == nil {
                StatusTag(text: tr("必选", "Required"), color: P.hold, pillFill: P.warning)
            }
            Spacer(minLength: 8)
            let prompt = tr("选择应用", "Pick an app")
            SeedSelect(
                tr("共享应用", "Shared app"),
                selection: $state.privateApp,
                options: SettingsView.appSelectOptions(apps: apps, emptyTitle: prompt, selection: state.privateApp),
                placeholder: prompt,
                fallbackTitle: state.privateApp.isEmpty ? nil : state.privateApp,
                emptyText: tr("未检测到正在运行的应用", "No running apps found"),
                onOpen: { if !isStatic { apps = SettingsView.appChoices(state.privateApp) } }
            )
            .frame(width: 212)
            .obControl(tr("选择仅共享的应用", "App to share in Private mode"), hint: tr("仅发送这个应用的窗口，其他内容遮黑。", "Only this app's windows are sent. The rest is blacked out."))
            if !isStatic {
                Button {
                    apps = SettingsView.appChoices(state.privateApp)
                } label: {
                    Image(systemName: "arrow.clockwise").font(.system(size: 12, weight: .medium))
                }
                .buttonStyle(SeedIconButton(size: 32))
                .accessibilityLabel(tr("刷新应用列表", "Refresh running apps"))
                .help(tr("刷新正在运行的应用列表", "Refresh running apps"))
            }
        }
    }

    // MARK: - 2. Permissions

    var reportedPermissions: InputReadiness.Permissions {
        if let previewGrants {
            return .init(screenRecording: previewGrants[1], accessibility: previewGrants[0],
                         microphone: previewGrants[2] ? .allowed : .denied)
        }
        return perms.grants ?? state.currentPermissions()
    }
    var axGranted: Bool { reportedPermissions.accessibility }
    var screenGranted: Bool { reportedPermissions.screenRecording && (previewGrants != nil || !state.screenCaptureRefused) }
    var micGranted: Bool { previewGrants?[2] ?? (reportedPermissions.microphone == .allowed || mic.status == .authorized) }
    var grants: [Bool] { [axGranted, screenGranted, micGranted] }
    var grantedCount: Int { grants.filter { $0 }.count }

    struct PermissionInfo {
        let icon, name, why, pane: String
    }

    static func permissionInfo(pushToTalk: Bool) -> [PermissionInfo] {
        [
            PermissionInfo(icon: "hand.tap.fill", name: ControlPermission.displayName(),
                           why: tr("点击控件与输入文字", "Click controls and type"), pane: "Privacy_Accessibility"),
            PermissionInfo(icon: "rectangle.dashed.badge.record", name: tr("屏幕录制", "Screen Recording"),
                           why: tr("查看共享画面", "See the shared screen"), pane: "Privacy_ScreenCapture"),
            PermissionInfo(icon: "mic.fill", name: tr("麦克风", "Microphone"),
                           why: pushToTalk ? tr("按住说话与连续语音", "Hold to talk and live voice")
                                           : tr("实时语音聆听", "Hands-free live voice"), pane: "Privacy_Microphone"),
        ]
    }

    @ViewBuilder var permissionsStep: some View {
        let focus = PermissionFocus.rows(grants)
        let info = Self.permissionInfo(pushToTalk: state.usesPushToTalkShortcut)
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 8) {
                Text(tr("系统权限", "System permissions"))
                    .font(T.label)
                    .foregroundStyle(P.ink2)
                Spacer()
                StatusTag(
                    text: "\(grantedCount)/3",
                    color: grantedCount == 3 ? P.success : P.ink2,
                    symbol: grantedCount == 3 ? "checkmark" : nil,
                    pillFill: grantedCount == 3 ? P.positive : P.quiet
                )
            }
            .padding(.horizontal, 4)

            if let resumeNote = permissionResumeBanner {
                HStack(spacing: 8) {
                    Image(systemName: "checkmark.circle.fill")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(P.success)
                    Text(resumeNote)
                        .font(T.callout.weight(.medium))
                        .foregroundStyle(P.success)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 10)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(P.positive, in: RoundedRectangle(cornerRadius: Theme.Radius.tray, style: .continuous))
            } else if let staleKind = resumedStalePermissionKind {
                PermissionRelaunchStaleBanner(state: state, kind: staleKind)
            }

            SeedCard(padding: 0) {
                VStack(spacing: 0) {
                    ForEach(0..<3, id: \.self) { i in
                        if i > 0 { SeedInsetDivider(leading: 60) }
                        if focus[i] == .done {
                            permissionDone(info[i])
                        } else {
                            permissionRow(i, info[i], current: focus[i] == .current)
                        }
                    }
                }
            }

            if !axGranted || !screenGranted {
                let resumedKind = state.resumedPermissionFlow?.pendingKind
                let missing = PermissionRecovery.missingResettablePermissions(
                    from: reportedPermissions,
                    screenCaptureRefused: previewGrants == nil && state.screenCaptureRefused
                ).filter {
                    openedPanes.contains($0.settingsPane)
                        || state.permissionRepairs[$0] != nil
                        || resumedKind == $0
                }
                PermissionRepairControls(state: state, missing: missing)
                    .padding(.top, 4)
                    .padding(.horizontal, 4)
            }
        }
    }

    var resumedStalePermissionKind: PermissionKind? {
        guard let resumed = state.resumedPermissionFlow else { return nil }
        let refused = previewGrants == nil && state.screenCaptureRefused
        guard resumed.stillMissingAfterRelaunch(in: reportedPermissions, screenCaptureRefused: refused) else {
            return nil
        }
        return resumed.pendingKind
    }

    var permissionResumeBanner: String? {
        guard !isStatic, let resumed = state.resumedPermissionFlow else { return nil }
        let refused = state.screenCaptureRefused
        guard resumed.pendingKind.isGranted(in: reportedPermissions, screenCaptureRefused: refused) else { return nil }
        if let next = resumed.nextMissing(in: reportedPermissions, screenCaptureRefused: refused) {
            return tr(
                "「\(resumed.pendingKind.displayName())」已生效，点击下方继续完成「\(next.displayName())」（\(grantedCount)/3）",
                "\(resumed.pendingKind.displayName()) is active. Continue with \(next.displayName()) below (\(grantedCount)/3)."
            )
        }
        return tr("全部 3 项系统权限已就绪。", "All 3 macOS permissions are ready.")
    }

    func openPermissionWithGuide(_ kind: PermissionKind) {
        openedPanes.insert(kind.settingsPane)
        switch kind {
        case .accessibility:
            state.rememberPermissionFlowResume(surface: .onboarding, kind: .accessibility)
            PermissionsModel.open(kind.settingsPane)
            state.showPermissionGuide(.accessibility, true)
        case .screenRecording:
            state.rememberPermissionFlowResume(surface: .onboarding, kind: .screenRecording)
            state.openScreenRecordingSettings(fromSetup: true)
            state.showPermissionGuide(.screenRecording, true)
        case .microphone:
            state.resumedPermissionFlow = nil
            Task {
                await mic.resolve { PermissionsModel.open(kind.settingsPane) }
                perms.refresh()
            }
        }
    }

    /// An allowed permission, folded to one line.
    func permissionDone(_ p: PermissionInfo) -> some View {
        HStack(spacing: 12) {
            Image(systemName: p.icon)
                .font(.system(size: 14, weight: .semibold))
                .foregroundStyle(P.success)
                .frame(width: 32, height: 32)
                .background(P.positive, in: RoundedRectangle(cornerRadius: Theme.Radius.control, style: .continuous))
                .accessibilityHidden(true)
            Text(p.name)
                .font(T.headline)
                .foregroundStyle(P.ink)
            Spacer()
            SetupStatus(on: true, onText: tr("已授权", "Allowed"))
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 14)
        .accessibilityElement(children: .ignore)
        .obLabel(tr("\(p.name)，已授权", "\(p.name): allowed"))
    }

    func permissionRow(_ i: Int, _ p: PermissionInfo, current: Bool) -> some View {
        let isMic = i == 2
        let sawFrame = i == 1 && previewGrants == nil && InputReadiness.framesSeen(lastFrame: state.permissionFrame)
        let repair = PermissionKind(settingsPane: p.pane).flatMap { state.permissionRepairs[$0]?.status }
        let offText = repair ?? (current ? tr("下一项", "Next") : tr("未开启", "Not yet"))
        let spoken = repair.map { p.name + " " + $0 } ?? tr("\(p.name)，未授权", "\(p.name): not allowed yet")
        let isMicNotAsked = isMic && (reportedPermissions.microphone == .notAsked || mic.status == .notDetermined)
        let button = isMicNotAsked ? tr("允许", "Allow") : tr("打开设置", "Open Settings")
        let buttonAction = {
            if let kind = PermissionKind(settingsPane: p.pane) {
                openPermissionWithGuide(kind)
            } else {
                openedPanes.insert(p.pane)
                PermissionsModel.open(p.pane)
            }
        }
        let buttonLabel = isMicNotAsked ? tr("允许\(p.name)", "Allow \(p.name)") : tr("打开\(p.name)系统设置", "Open System Settings for \(p.name)")
        let buttonHint = sawFrame ? tr("在系统设置中核对屏幕录制权限。", "Check Screen Recording in System Settings.") : isMicNotAsked ? tr("系统将询问是否允许。", "macOS asks you once") : tr("在隐私与安全性中的\(p.name)页面允许 StarDive。", "Opens Privacy & Security > \(p.name). Turn on StarDive there.")
        return HStack(spacing: 12) {
            Image(systemName: p.icon)
                .font(.system(size: 14, weight: .semibold))
                .foregroundStyle(current ? P.accent : P.ink2)
                .frame(width: 32, height: 32)
                .background(current ? P.tint : P.elevated, in: RoundedRectangle(cornerRadius: Theme.Radius.control, style: .continuous))
                .overlay(
                    RoundedRectangle(cornerRadius: Theme.Radius.control, style: .continuous)
                        .stroke(current ? P.accent.opacity(0.22) : P.hairline, lineWidth: 0.75)
                )
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 4) {
                Text(p.name)
                    .font(T.headline)
                    .foregroundStyle(P.ink)
                Text(sawFrame ? tr("已收到画面，但 macOS 尚未确认授权。", "A frame arrived, but macOS hasn’t confirmed access.") : p.why)
                    .font(T.callout)
                    .lineSpacing(Theme.Leading.compact)
                    .foregroundStyle(P.ink2)
                    .fixedSize(horizontal: false, vertical: true)
                if isMic, let note = micNote {
                    Text(note).font(T.callout.weight(.semibold)).foregroundStyle(P.hold)
                }
                if i == 0, let note = ControlPermission.displayNote() {
                    Text(note).font(T.callout).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
                }
            }
            .accessibilityElement(children: .combine)
            Spacer(minLength: 12)
            SetupStatus(on: false, onText: tr("已授权", "Allowed"),
                        offText: sawFrame ? tr("收到过画面", "Frame received") : offText,
                        accentOff: current && repair == nil && !sawFrame)
                .accessibilityElement(children: .ignore)
                .obLabel(sawFrame ? tr("屏幕录制，收到过画面，权限待核实。", "Screen Recording. Frame received. Access unconfirmed.") : spoken)
                .accessibilityAddTraits(.isStaticText)
            if current {
                Button(action: buttonAction) {
                    Text(button).frame(minWidth: 56)
                }
                .buttonStyle(SeedPrimaryButton())
                .disabled(isMic ? mic.requesting : state.resettingPermission)
                .obControl(buttonLabel, hint: buttonHint)
            } else {
                Button(action: buttonAction) {
                    Text(button).frame(minWidth: 56)
                }
                .buttonStyle(SeedSecondaryButton())
                .disabled(isMic ? mic.requesting : state.resettingPermission)
                .obControl(buttonLabel, hint: buttonHint)
            }
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 14)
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
        let shape = RoundedRectangle(cornerRadius: Theme.Radius.control, style: .continuous)
        HStack {
            Text(text).font(mono ? T.mono : T.body)
                .foregroundStyle(placeholder ? P.ink2 : P.ink).lineLimit(1)
            Spacer(minLength: 4)
            if menu { Image(systemName: "chevron.up.chevron.down").font(.system(size: 10, weight: .semibold)).foregroundStyle(P.ink2) }
        }
        .padding(.horizontal, 12).frame(height: 36)
        .background(P.elevated, in: shape)
        .overlay(shape.stroke(P.hairlineStrong, lineWidth: 0.75))
        .shadow(color: P.shadowPaper, radius: 1, y: 1)
    }
}
