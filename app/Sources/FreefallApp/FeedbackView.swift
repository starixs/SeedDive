import AppKit
import FreefallClient
import FreefallCore
import SwiftUI
import UniformTypeIdentifiers

/// Dual-edition feedback window:
/// - Official builds submit directly to the Raixis backend (`POST /api/feedback/bug`).
/// - Open-source builds default to GitHub Issues & Private Security Advisories with zero remote upload.
struct FeedbackView: View {
    @ObservedObject var state: AppState
    let context: UserFeedback.Context
    var dismiss: () -> Void = {}

    @Environment(\.onboardingStatic) private var preview
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @StateObject private var wechatQRStore: FeedbackWeChatQRStore
    @ViewState private var draft = UserFeedback.Draft()
    @ViewState private var useRaixisFormInOSS = false
    @ViewState private var showDiagnosticPreview = false
    @ViewState private var cachedPreviewReport = ""
    @ViewState private var errorNote: String?
    @ViewState private var receipt: (id: String, message: String)?
    @ViewState private var copiedTicketID = false
    @ViewState private var ossStatusNote: String?
    @ViewState private var ossStatusIsError = false
    @ViewState private var initialized = false
    @ViewState private var showWeChatPopover: Bool
    @ViewState private var wechatButtonHovered = false

    init(
        state: AppState,
        context: UserFeedback.Context,
        dismiss: @escaping () -> Void = {},
        previewWeChatPopover: Bool = false,
        wechatQRStore: FeedbackWeChatQRStore? = nil
    ) {
        self.state = state
        self.context = context
        self.dismiss = dismiss
        _showWeChatPopover = State(initialValue: previewWeChatPopover)
        _wechatQRStore = StateObject(wrappedValue: wechatQRStore ?? FeedbackWeChatQRStore())
    }

    private var showsOfficialForm: Bool {
        UserFeedback.prefersOfficialFlow(edition: state.edition) || useRaixisFormInOSS
    }

    private var showsOfficialFooterBar: Bool {
        showsOfficialForm && receipt == nil
    }

    private var popoverAnimation: Animation? {
        (reduceMotion || Theme.Motion.reduce) ? nil : .spring(response: 0.22, dampingFraction: 0.88)
    }

    var body: some View {
        ZStack(alignment: .bottomLeading) {
            VStack(alignment: .leading, spacing: 0) {
                header
                Rectangle().fill(P.hairline).frame(height: 1)
                ScrollView {
                    VStack(alignment: .leading, spacing: 14) {
                        if showsOfficialForm {
                            officialContent
                        } else {
                            openSourceContent
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 24)
                    .padding(.vertical, 14)
                }
                .scrollBounceBehavior(.basedOnSize)
                if showsOfficialFooterBar {
                    Rectangle().fill(P.hairline).frame(height: 1)
                    officialFooterBar
                }
            }

            if showWeChatPopover && showsOfficialFooterBar {
                // Covers the full window behind the popover so clicking blank space or
                // clicking the trigger button again dismisses cleanly with zero re-open flicker.
                Color.clear
                    .contentShape(Rectangle())
                    .onTapGesture { setWeChatPopover(false) }
                    .accessibilityHidden(true)

                WeChatFeedbackPopoverCard(
                    store: wechatQRStore,
                    preview: preview,
                    arrowCenterX: 67,
                    onRetry: { wechatQRStore.refresh(allowRemote: !preview) }
                )
                .padding(.leading, 14)
                .padding(.bottom, 50)
                .transition((reduceMotion || Theme.Motion.reduce)
                            ? .opacity
                            : .opacity.combined(with: .scale(scale: 0.96, anchor: .bottomLeading)))
                .zIndex(2)

                Button("") { setWeChatPopover(false) }
                    .keyboardShortcut(.cancelAction)
                    .buttonStyle(.plain)
                    .frame(width: 0, height: 0)
                    .opacity(0)
                    .accessibilityHidden(true)
            }
        }
        .frame(width: showsOfficialForm ? 488 : 464, height: showsOfficialForm ? 692 : 504)
        .font(T.body)
        .foregroundStyle(P.ink)
        .background(P.surface)
        .tint(P.brand)
        .buttonStyle(SeedSecondaryButton())
        .toggleStyle(SeedSwitch())
        .ignoresSafeArea()
        .onAppear { seedInitialState() }
        .onChange(of: state.raixisStatus) { _, _ in
            if draft.email.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                let mail = state.raixisProfileEmail
                if !mail.isEmpty { draft.email = mail }
            }
        }
        .onChange(of: state.feedbackSubmitting) { _, submitting in
            if submitting && showWeChatPopover {
                setWeChatPopover(false)
            }
        }
        .onExitCommand {
            if showWeChatPopover {
                setWeChatPopover(false)
            }
        }
        .onKeyPress(.escape) {
            guard showWeChatPopover else { return .ignored }
            setWeChatPopover(false)
            return .handled
        }
        .onDisappear {
            wechatQRStore.cancel()
            if !preview { state.cancelFeedbackSubmission() }
        }
    }

    private func setWeChatPopover(_ open: Bool) {
        if open {
            wechatQRStore.refresh(allowRemote: !preview)
        }
        withAnimation(popoverAnimation) {
            showWeChatPopover = open
        }
    }

    private func seedInitialState() {
        guard !initialized else { return }
        initialized = true
        draft.title = context.prefilledTitle
        draft.includeDiagnostics = context.defaultIncludeDiagnostics
        if let problem = context.prefilledProblem?.trimmingCharacters(in: .whitespacesAndNewlines), !problem.isEmpty {
            draft.description = tr("遇到提示：\(problem)\n\n补充说明：", "Shown error: \(problem)\n\nDetails: ")
        }
        let mail = state.raixisProfileEmail
        if !mail.isEmpty { draft.email = mail }
        if !preview && state.edition == .official && state.raixisStatus == .unchecked {
            state.refreshRaixisAccount(showError: false)
        }
        wechatQRStore.loadLocalIfNeeded()
    }

    private var header: some View {
        HStack(spacing: 10) {
            SeedMark(size: 20)
            Text(showsOfficialForm ? tr("提交反馈", "Send feedback") : tr("反馈与报障", "Feedback & issues"))
                .font(.system(size: 16, weight: .semibold))
                .accessibilityAddTraits(.isHeader)
            Spacer()
            if useRaixisFormInOSS && state.edition == .openSource {
                Button(tr("返回 GitHub 入口", "Back to GitHub")) {
                    useRaixisFormInOSS = false
                    errorNote = nil
                }
                .buttonStyle(SeedActionLink())
            } else {
                StatusTag(
                    text: state.edition == .official
                        ? tr("官方发行版", "Official")
                        : tr("开源自编译版", "Open-source"),
                    color: P.ink2,
                    pillFill: P.quiet
                )
            }
        }
        .padding(.top, 34)
        .padding(.bottom, 12)
        .padding(.horizontal, 24)
        .background(P.surfaceSunken)
    }

    // MARK: - Official Edition (Raixis Backend)

    @ViewBuilder
    private var officialContent: some View {
        if let receipt {
            receiptView(id: receipt.id, message: receipt.message)
        } else if !state.raixisStatus.isSignedIn {
            signInRequiredView
        } else {
            officialFormView
        }
    }

    private var signInRequiredView: some View {
        VStack(alignment: .leading, spacing: 16) {
            SeedCard(padding: 16, fill: P.warning, border: P.hold.opacity(0.32)) {
                VStack(alignment: .leading, spacing: 8) {
                    Label(tr("提交反馈需要先登录锐识账号", "Sign in with Raixis to submit feedback"),
                          systemImage: "person.crop.circle.badge.exclamationmark")
                        .font(T.headline)
                        .foregroundStyle(P.hold)
                    PreferenceHint(
                        tr("官方发行版反馈会直接发送到锐识团队并关联你的账号与跟进邮箱。你也可以先离线复制脱敏诊断报告。",
                           "Official release feedback is sent directly to the Raixis team under your account. You can also copy a redacted diagnostic report offline.")
                    )
                }
            }
            HStack(spacing: 12) {
                if state.raixisStatus == .signingIn {
                    if !preview { ProgressView().controlSize(.small) }
                    Text(tr("请在浏览器完成登录…", "Finish sign-in in your browser…"))
                        .font(T.callout).foregroundStyle(P.ink2)
                    Button(tr("取消", "Cancel")) { state.cancelRaixisSignIn() }
                        .buttonStyle(SeedActionLink())
                } else {
                    Button(tr("登录锐识账号", "Sign in with Raixis")) { state.signInRaixis() }
                        .buttonStyle(SeedPrimaryButton())
                    Button(tr("刷新状态", "Refresh")) { state.refreshRaixisAccount(showError: true) }
                        .buttonStyle(SeedActionLink())
                }
            }
            if case .failed(let msg) = state.raixisStatus {
                PreferenceHint(msg, color: P.danger)
            }
            SeedInsetDivider()
            diagnosticCopyRow
        }
    }

    private var officialFormView: some View {
        VStack(alignment: .leading, spacing: 12) {
            if context.source == .problem {
                SeedCard(padding: 10, fill: P.negative, border: P.danger.opacity(0.28)) {
                    HStack(spacing: 8) {
                        Image(systemName: "exclamationmark.triangle.fill").foregroundStyle(P.danger)
                        Text(tr("已从报错现场打开，默认勾选附带脱敏诊断报告。", "Opened from an error card. Redacted diagnostics are pre-selected."))
                            .font(T.callout).foregroundStyle(P.danger)
                    }
                }
            }

            VStack(alignment: .leading, spacing: 5) {
                Text(tr("反馈类型", "Type")).font(T.label).foregroundStyle(P.ink2)
                SetupSegments(
                    label: tr("反馈类型", "Type"),
                    options: UserFeedback.Kind.allCases.map { ($0, $0.title) },
                    selection: $draft.kind
                )
            }

            if draft.kind == .bug || draft.kind == .experience {
                PreferenceRow(tr("涉及模块", "Area")) {
                    SeedSelect(
                        tr("涉及模块", "Area"),
                        selection: $draft.area,
                        options: UserFeedback.Area.allCases.map { SeedSelectOption($0, title: $0.title) },
                        fallbackTitle: draft.area.title
                    )
                    .frame(width: 224)
                }
            } else if draft.kind == .billing {
                SeedCard(padding: 10, fill: P.tint, border: P.accent.opacity(0.24)) {
                    PreferenceHint(
                        tr("账号与积分问题会自动关联当前锐识账号，方便核查扣费记录与积分余额。",
                           "Account and credit reports are linked to your signed-in Raixis account."),
                        color: P.accent
                    )
                }
            }

            VStack(alignment: .leading, spacing: 5) {
                Text(tr("标题", "Title")).font(T.label).foregroundStyle(P.ink2)
                TextField(tr("一句话概括问题或建议", "Short summary of the issue or idea"), text: $draft.title)
                    .modifier(SeedField())
                    .accessibilityLabel(tr("反馈标题", "Feedback title"))
            }

            VStack(alignment: .leading, spacing: 5) {
                Text(tr("详细说明", "Details")).font(T.label).foregroundStyle(P.ink2)
                ZStack(alignment: .topLeading) {
                    TextEditor(text: $draft.description)
                        .font(T.body)
                        .scrollContentBackground(.hidden)
                        .padding(8)
                        .frame(minHeight: 72, maxHeight: 88)
                        .accessibilityLabel(tr("详细说明", "Details"))
                    if draft.description.isEmpty {
                        Text(tr("请描述发生了什么以及你的预期，勿粘贴密钥、密码或个人敏感内容。",
                                "Describe what happened and what you expected. Do not include keys, passwords, or confidential content."))
                            .font(T.callout)
                            .foregroundStyle(P.ink3)
                            .padding(.horizontal, 13)
                            .padding(.vertical, 10)
                            .allowsHitTesting(false)
                    }
                }
                .background(P.elevated, in: RoundedRectangle(cornerRadius: Theme.Radius.control, style: .continuous))
                .overlay(
                    RoundedRectangle(cornerRadius: Theme.Radius.control, style: .continuous)
                        .stroke(P.hairlineStrong, lineWidth: 0.75)
                )
            }

            VStack(alignment: .leading, spacing: 5) {
                Text(tr("联系邮箱", "Contact email")).font(T.label).foregroundStyle(P.ink2)
                TextField("name@example.com", text: $draft.email)
                    .modifier(SeedField())
                    .accessibilityLabel(tr("联系邮箱", "Contact email"))
            }

            // Optional user-selected screenshots (never auto-captured)
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Text(tr("脱敏截图（可选，最多 \(UserFeedback.maxImages) 张，不自动截屏）",
                            "Screenshots (optional, up to \(UserFeedback.maxImages), never auto-captured)"))
                        .font(T.callout).foregroundStyle(P.ink2)
                    Spacer()
                    Button(tr("选择图片…", "Add images…")) { pickImages() }
                        .buttonStyle(SeedActionLink())
                        .disabled(state.feedbackSubmitting || draft.imagePaths.count >= UserFeedback.maxImages)
                }
                if !draft.imagePaths.isEmpty {
                    VStack(alignment: .leading, spacing: 6) {
                        ForEach(draft.imagePaths, id: \.self) { path in
                            HStack(spacing: 8) {
                                Image(systemName: "photo").foregroundStyle(P.ink2)
                                Text(URL(fileURLWithPath: path).lastPathComponent)
                                    .font(T.callout).lineLimit(1).truncationMode(.middle)
                                Spacer()
                                Button {
                                    draft.imagePaths.removeAll { $0 == path }
                                } label: {
                                    Image(systemName: "xmark").font(.system(size: 11, weight: .semibold))
                                }
                                .buttonStyle(SeedIconButton(size: 22))
                                .accessibilityLabel(tr("移除图片", "Remove image"))
                            }
                            .padding(.horizontal, 10)
                            .padding(.vertical, 6)
                            .background(P.surfaceSunken, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                        }
                    }
                }
            }

            // Redacted diagnostic report opt-in + expandable preview
            SeedCard(padding: 12) {
                VStack(alignment: .leading, spacing: 8) {
                    Toggle(isOn: $draft.includeDiagnostics) {
                        VStack(alignment: .leading, spacing: 3) {
                            Text(tr("附带脱敏诊断报告", "Include redacted diagnostic report"))
                                .font(T.headline)
                            Text(tr("含版本、模式、权限状态与脱敏错误日志；不含密钥、指令正文与屏幕画面。",
                                    "Includes versions, mode, permissions and redacted error logs. No keys, prompts or screenshots."))
                                .font(T.caption).foregroundStyle(P.ink2)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }
                    HStack {
                        Button(showDiagnosticPreview ? tr("收起报告预览", "Hide report preview") : tr("预览报告内容", "Preview report")) {
                            toggleReportPreview()
                        }
                        .buttonStyle(SeedActionLink())
                        Spacer()
                    }
                    if showDiagnosticPreview {
                        ScrollView {
                            Text(cachedPreviewReport)
                                .font(T.mono)
                                .foregroundStyle(P.ink2)
                                .textSelection(.enabled)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .padding(8)
                        }
                        .frame(maxHeight: 110)
                        .background(P.surface, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                        .overlay(RoundedRectangle(cornerRadius: 8, style: .continuous).stroke(P.hairline, lineWidth: 0.75))
                    }
                }
            }

            if let errorNote {
                PreferenceHint(errorNote, color: P.danger)
            }
        }
    }

    private var officialFooterBar: some View {
        HStack(spacing: 10) {
            if state.feedbackSubmitting {
                if !preview { ProgressView().controlSize(.small) }
                Text(tr("正在提交…", "Submitting…")).font(T.callout).foregroundStyle(P.ink2)
            } else {
                wechatGroupButton
            }
            Spacer()
            if state.raixisStatus.isSignedIn {
                Button(tr("取消", "Cancel")) {
                    state.cancelFeedbackSubmission()
                    dismiss()
                }
                Button(tr("提交反馈", "Submit feedback")) {
                    submitOfficial()
                }
                .buttonStyle(SeedPrimaryButton())
                .disabled(state.feedbackSubmitting)
            } else {
                Button(tr("关闭", "Close")) {
                    dismiss()
                }
            }
        }
        .padding(.horizontal, 24)
        .padding(.vertical, 12)
        .background(P.surfaceSunken)
    }

    /// Unified single hit target wrapping both the green WeChat icon and label inside one tinted pill.
    private var wechatGroupButton: some View {
        let highlighted = showWeChatPopover || wechatButtonHovered
        return Button {
            setWeChatPopover(!showWeChatPopover)
        } label: {
            HStack(spacing: 6) {
                WeChatBrandIcon(size: 16)
                Text(tr("加入微信反馈群", "WeChat feedback group"))
                    .font(.system(size: 12.5, weight: .medium))
                    .foregroundStyle(P.accent)
                    .lineLimit(1)
            }
            .padding(.horizontal, 8)
            .frame(minHeight: 30)
            .background(highlighted ? P.tint : .clear, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
            .contentShape(RoundedRectangle(cornerRadius: 8, style: .continuous))
        }
        .buttonStyle(.plain)
        .padding(.leading, -6)
        .onHover { wechatButtonHovered = $0 }
        .accessibilityLabel(tr("加入微信反馈群", "Join WeChat feedback group"))
        .accessibilityHint(tr("显示或收起 StarDive 反馈群二维码", "Show or hide the StarDive feedback group QR code"))
        .accessibilityAddTraits(showWeChatPopover ? .isSelected : [])
    }

    private func receiptView(id: String, message: String) -> some View {
        VStack(spacing: 16) {
            Image(systemName: "checkmark.circle.fill")
                .font(.system(size: 38))
                .foregroundStyle(P.success)
                .padding(.top, 24)
            Text(tr("反馈已提交", "Feedback sent"))
                .font(.system(size: 18, weight: .semibold))
            Text(message)
                .font(T.callout)
                .foregroundStyle(P.ink2)
                .multilineTextAlignment(.center)
            HStack(spacing: 10) {
                Text(tr("编号：\(id)", "ID: \(id)"))
                    .font(T.mono)
                    .foregroundStyle(P.ink)
                    .textSelection(.enabled)
                Button(copiedTicketID ? tr("已复制", "Copied") : tr("复制", "Copy")) {
                    copiedTicketID = state.pasteboard.write(id)
                }
                .buttonStyle(SeedActionLink())
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 8)
            .background(P.surfaceSunken, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
            HStack(spacing: 12) {
                Button(tr("继续反馈", "Send another")) {
                    receipt = nil
                    copiedTicketID = false
                    draft.title = ""
                    draft.description = ""
                    draft.imagePaths = []
                    errorNote = nil
                }
                Button(tr("完成", "Done")) { dismiss() }
                    .buttonStyle(SeedPrimaryButton())
            }
            .padding(.top, 8)
        }
        .frame(maxWidth: .infinity)
    }

    // MARK: - Open-Source Edition (GitHub-First, Zero Remote Upload)

    private var openSourceContent: some View {
        VStack(alignment: .leading, spacing: 12) {
            SeedCard(padding: 12) {
                HStack(alignment: .top, spacing: 9) {
                    Image(systemName: "checkmark.shield.fill")
                        .foregroundStyle(P.success)
                    Text(tr("开源自编译版不自动向远程服务器上传数据，反馈以 GitHub 为主，提交前均由你手动复核。",
                            "Open-source builds never upload data automatically. Feedback uses GitHub so you can review everything before posting."))
                        .font(T.callout)
                        .foregroundStyle(P.ink2)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }

            ossActionCard(
                title: tr("报告 Bug（GitHub Issue）", "Report a bug (GitHub Issue)"),
                detail: tr("自动复制脱敏诊断报告并打开预填版本与模式的 bug_report 模板。",
                           "Copies a redacted diagnostic report and opens the prefilled bug_report template."),
                badge: tr("自动复制报告", "Copies report"),
                badgeColor: P.accent,
                badgeFill: P.tint,
                emphasized: true
            ) {
                let res = state.openGitHubBugReport(context: context)
                ossStatusIsError = !res.opened
                if res.copied && res.opened {
                    ossStatusNote = tr("已复制脱敏诊断报告并打开浏览器，请在粘贴前自行核对。",
                                       "Redacted diagnostic report copied and GitHub opened. Review before pasting.")
                } else if res.opened {
                    ossStatusNote = tr("已打开 GitHub 页面，但未能复制诊断报告。", "Opened GitHub, but could not copy the report.")
                } else {
                    ossStatusNote = tr("无法自动打开浏览器，请手动访问 github.com/starixs/StarDive/issues。",
                                       "Could not open your browser. Visit github.com/starixs/StarDive/issues.")
                }
            }

            if let ossStatusNote {
                PreferenceHint(ossStatusNote, color: ossStatusIsError ? P.danger : P.success)
            }

            ossActionCard(
                title: tr("功能建议（GitHub Issue）", "Request a feature (GitHub Issue)"),
                detail: tr("打开 feature_request 模板，描述使用场景与期望行为。",
                           "Opens feature_request.yml to describe your use case and proposed behavior.")
            ) {
                let ok = state.openGitHubFeatureRequest()
                if !ok {
                    ossStatusIsError = true
                    ossStatusNote = tr("无法自动打开浏览器。", "Could not open your browser.")
                }
            }

            ossActionCard(
                title: tr("报告安全或隐私漏洞", "Report a security or privacy issue"),
                detail: tr("前往 GitHub 私密漏洞报告，切勿在公开 Issue 贴密钥、对话正文或桌面截图。",
                           "Opens a private GitHub Security Advisory. Never post keys or screenshots in public issues."),
                badge: tr("私密通道", "Private"),
                badgeColor: P.hold,
                badgeFill: P.warning
            ) {
                let ok = state.openGitHubSecurityAdvisory()
                if !ok {
                    ossStatusIsError = true
                    ossStatusNote = tr("无法自动打开浏览器。", "Could not open your browser.")
                }
            }

            SeedInsetDivider().padding(.vertical, 2)
            diagnosticCopyRow

            if state.raixisStatus.isSignedIn {
                SeedInsetDivider().padding(.vertical, 2)
                Button {
                    if draft.email.isEmpty { draft.email = state.raixisProfileEmail }
                    draft.kind = .billing
                    useRaixisFormInOSS = true
                } label: {
                    HStack {
                        VStack(alignment: .leading, spacing: 2) {
                            Text(tr("锐识账号 / 积分问题私密反馈", "Private Raixis account / credits feedback"))
                                .font(T.headline)
                                .foregroundStyle(P.accent)
                            Text(tr("你已登录锐识账号，可直接向锐识团队提交账号或积分问题。",
                                    "You are signed in to Raixis and can send account or billing issues directly."))
                                .font(T.caption)
                                .foregroundStyle(P.ink2)
                        }
                        Spacer()
                        Image(systemName: "chevron.right").font(T.caption).foregroundStyle(P.accent)
                    }
                    .padding(12)
                    .background(P.tint, in: RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous))
                }
                .buttonStyle(.plain)
            }
        }
    }

    private func ossActionCard(
        title: String,
        detail: String,
        badge: String? = nil,
        badgeColor: Color = P.ink2,
        badgeFill: Color = P.quiet,
        emphasized: Bool = false,
        action: @escaping () -> Void
    ) -> some View {
        Button(action: action) {
            HStack(spacing: 12) {
                VStack(alignment: .leading, spacing: 4) {
                    HStack(spacing: 8) {
                        Text(title).font(T.headline).foregroundStyle(P.ink)
                        if let badge {
                            StatusTag(text: badge, color: badgeColor, pillFill: badgeFill)
                        }
                    }
                    Text(detail)
                        .font(T.callout)
                        .foregroundStyle(P.ink2)
                        .fixedSize(horizontal: false, vertical: true)
                }
                Spacer(minLength: 4)
                Image(systemName: "arrow.up.right")
                    .font(.system(size: 12, weight: .semibold))
                    .foregroundStyle(emphasized ? P.accent : P.ink3)
            }
            .padding(13)
            .frame(maxWidth: .infinity, alignment: .leading)
            .background(emphasized ? P.elevated : P.surface, in: RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous))
            .overlay(
                RoundedRectangle(cornerRadius: Theme.Radius.card, style: .continuous)
                    .stroke(emphasized ? P.hairlineStrong : P.hairline, lineWidth: emphasized ? 1 : 0.75)
            )
            .shadow(color: emphasized ? P.shadowPaper : .clear, radius: 3, y: 1)
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }

    private var diagnosticCopyRow: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 10) {
                Button(tr("仅复制脱敏诊断报告", "Copy redacted diagnostic report")) {
                    let ok = state.pasteboard.write(state.diagnosticReport())
                    ossStatusIsError = !ok
                    ossStatusNote = ok ? tr("已复制脱敏诊断报告。", "Redacted diagnostic report copied.")
                        : tr("复制失败。", "Could not copy.")
                }
                Button(showDiagnosticPreview ? tr("收起预览", "Hide preview") : tr("预览内容", "Preview")) {
                    toggleReportPreview()
                }
                .buttonStyle(SeedActionLink())
                Spacer()
            }
            if showDiagnosticPreview {
                ScrollView {
                    Text(cachedPreviewReport)
                        .font(T.mono)
                        .foregroundStyle(P.ink2)
                        .textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(8)
                }
                .frame(maxHeight: 110)
                .background(P.surfaceSunken, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
                .overlay(RoundedRectangle(cornerRadius: 8, style: .continuous).stroke(P.hairline, lineWidth: 0.75))
            }
        }
    }

    // MARK: - Actions

    private func toggleReportPreview() {
        if !showDiagnosticPreview {
            cachedPreviewReport = preview
                ? "StarDive report (no keys, no request text, no screen content)\nApp: \(StarDive.version)\nMode: \(state.mode.rawValue), capture: \(state.captureMode.rawValue)\nModel: \(state.provider) / \(state.model)"
                : state.compactDiagnosticReportForFeedback()
        }
        showDiagnosticPreview.toggle()
    }

    private func pickImages() {
        guard !preview else { return }
        let panel = NSOpenPanel()
        panel.canChooseFiles = true
        panel.canChooseDirectories = false
        panel.allowsMultipleSelection = true
        panel.allowedContentTypes = [.png, .jpeg, .webP]
        panel.prompt = tr("添加截图", "Attach")
        guard panel.runModal() == .OK else { return }
        errorNote = nil
        for url in panel.urls {
            guard draft.imagePaths.count < UserFeedback.maxImages else {
                errorNote = UserFeedback.ValidationError.tooManyImages.message
                break
            }
            let path = url.path
            if draft.imagePaths.contains(path) { continue }
            let size = (try? url.resourceValues(forKeys: [.fileSizeKey]).fileSize).map(Int64.init)
            if let err = UserFeedback.validateImage(path: path, fileSize: size) {
                errorNote = err.message
                continue
            }
            draft.imagePaths.append(path)
        }
    }

    private func submitOfficial() {
        errorNote = nil
        state.submitFeedback(draft: draft, context: context) { result in
            switch result {
            case .submitted(let id, let message):
                receipt = (id, message)
            case .authRequired(let msg):
                errorNote = msg
            case .failed(let msg):
                errorNote = msg
            }
        }
    }
}
