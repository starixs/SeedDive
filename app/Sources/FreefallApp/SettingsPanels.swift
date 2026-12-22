import FreefallClient
import FreefallCore
import SwiftUI

extension SettingsView {
    var startupSection: some View {
        PreferenceGroup(tr("启动与更新", "Startup and updates"), icon: "power") {
            Toggle(tr("登录时打开 StarDive", "Open StarDive at login"), isOn: Binding(get: { launchAtLogin }, set: { on in
                state.loginItem.set(on)
                launchAtLogin = state.loginItem.isOn
                launchNote = state.loginItem.note
            }))
            if let launchNote { PreferenceHint(launchNote) }
            PreferenceSwitch(tr("每天检查一次更新", "Check for updates daily"),
                             tr("只检查官方镜像与 GitHub 是否有新版本。下载需要你的确认，也可以在菜单栏手动检查。",
                                "Check Starixs mirror and GitHub for new releases. Downloads need your approval. You can also check from the menu bar."), $state.updateDaily)
        }
        .onAppear {
            guard !preview else { return }
            launchAtLogin = state.loginItem.isOn
            launchNote = state.loginItem.note
        }
    }

    @ViewBuilder var shortcuts: some View {
        PreferenceGroup(tr("唤起与输入", "Start and talk"), icon: "mic") {
            PreferenceRow(tr("按住说话", "Push to talk")) {
                ShortcutRecorder(current: state.companion.talk, others: [state.companion.stop, state.companion.open], clearable: false) {
                    if let shortcut = $0 { state.companion.talk = shortcut }
                }
            }
            PreferenceRow(tr("打开指令框", "Open the command box")) {
                ShortcutRecorder(current: state.companion.open, others: [state.companion.talk, state.companion.stop], clearable: true) {
                    state.companion.open = $0
                }
            }
            if let note = state.openShortcutNote { PreferenceHint(note, color: P.danger) }
            if state.companion.talk != .defaultTalk {
                Button(tr("恢复为 ⌃Space", "Restore ⌃Space")) { state.companion.talk = .defaultTalk }.buttonStyle(SeedActionLink())
            }
        }
        PreferenceGroup(tr("中断与取消", "Stop and dismiss"), icon: "stop.circle") {
            PreferenceRow(tr("立即停止所有任务", "Stop everything")) {
                SeedKeycap(text: "Esc"); SeedKeycap(text: "Esc")
            }
            PreferenceRow(tr("另一组停止快捷键", "Also stop with")) {
                ShortcutRecorder(current: state.companion.stop, others: [state.companion.talk, state.companion.open], clearable: true) {
                    state.companion.stop = $0
                }
            }
            PreferenceRow(tr("提交指令 / 取消", "Submit command / Cancel")) {
                SeedKeycap(text: "Return"); SeedKeycap(text: "Esc")
            }
            if let note = state.shortcutNote { PreferenceHint(note, color: P.danger) }
            PreferenceHint(tr("连续按两次 Esc 始终可以停止任务。系统已占用的组合键无法录入。敏感操作需点击确认。",
                              "Press Esc twice to stop at any time. macOS reserves some key combinations. Click to approve a sensitive action."))
        }
    }

    var captureNote: String {
        if state.linkedDisplays != nil {
            let scope = tr("仅操作屏可接收输入。参考屏的可见内容可能发给所选模型。镜像共享同一画面，麦克风只采集一次。",
                           "Only the input display accepts actions. The selected model can see reference screens. Mirrors share a view and the microphone is captured once.")
            return state.liveAudioNote + " " + scope
        }
        if state.usesSeedRealtime {
            let scope = state.captureMode == .app
                ? tr("只共享所选应用，其他区域会遮黑。", "Only the selected app is shared. Other areas are blacked out.")
                : tr("画面附带屏幕布局和屏内鼠标位置，其他屏幕不传画面。", "Frames include display layout and pointer position on this screen. Other screens stay private.")
            return state.seedRealtimeNote + " " + scope
        }
        if state.captureMode == .app {
            return tr("只发送所选应用的窗口，其他画面会遮黑。读取和操作都限于所选应用。",
                      "Only that app's windows are sent. Other areas are blacked out. StarDive reads and acts only in the selected app.")
        }
        if state.usesDoubaoLive {
            return state.usesRaixis
                ? tr("画面可能包括当前显示器上所有可见窗口。连续语音在停顿后向星图锐识发送录音片段，接受请求时才发送当前画面和应用文字。",
                     "A frame can show all visible windows. Hands-free voice sends a voice clip to Raixis after each pause, then a screen and app text for an accepted request.")
                : tr("画面可能包括当前显示器上所有可见窗口。豆包连续语音在停顿后发送录音片段，接受请求时才发送当前画面和应用文字。",
                     "A frame can show all visible windows. Doubao Live sends a voice clip to Volcengine Ark after each pause, then a screen and app text for an accepted request.")
        }
        return tr("共享时，当前显示器上所有可见窗口和前台应用文字都可能发给模型。语音按当前转写设置处理。",
                  "Screen sharing streams the visible windows and current app text to the model. Audio follows your speech settings.")
    }

    var appNotesDisclosure: String {
        guard SeedLanguage.chinese else { return Disclosure.appNotesLine(recipient: state.notesRecipient) }
        guard let recipient = state.notesRecipient else { return "当前规划模型在本机运行，应用备注也留在本机。" }
        return "仅当对应应用在前台或正在被操作时，备注才会随请求发给\(AppState.recipientLabel(recipient))。"
    }

    @ViewBuilder var privacy: some View {
        PreferenceGroup(tr("共享范围", "Sharing scope"), icon: "rectangle.on.rectangle") {
            SharingControls(state: state, apps: apps)
            Label(state.sendingText, systemImage: state.captureMode == .app ? "lock" : "display")
                .font(T.label).foregroundStyle(P.accent)
            PreferenceHint(state.disclosureText)
            PreferenceHint(captureNote)
            if appNotes.answer.enabled, !appNotes.answer.apps.isEmpty { PreferenceHint(appNotesDisclosure) }
            PreferenceSwitch(tr("让模型看到 StarDive", "Show StarDive to the model"),
                             tr("关闭后，模型看不到指针、提示和指令面板。系统截图仍会显示它们。",
                                "When off, the model cannot see the pointer, notices or command panel. They still appear in macOS screenshots."), $state.letModelSeeFreefall)
        }.onAppear { apps = preview ? ["Notes", "Safari"] : Self.appChoices(state.privateApp) }
        permissionsSection
        memorySection
        appNotesSection
    }

    static func appChoices(_ saved: String) -> [String] {
        var names = AppState.shareableApps()
        if !saved.isEmpty, !names.contains(saved) { names.insert(saved, at: 0) }
        return names
    }

    func permissionRow(_ name: String, _ ok: Bool, request: Bool = false, action: @escaping () -> Void) -> some View {
        PermissionSettingRow(name: name, allowed: ok, request: request, action: action)
    }

    var permissionsSection: some View {
        PreferenceGroup(tr("系统权限", "Permissions"), icon: "hand.raised") {
            let _ = (perms.accessibility, perms.screen)
            let granted = state.currentPermissions()
            let controlName = ControlPermission.displayName()
            let missingResettable = PermissionRecovery.missingResettablePermissions(from: granted)

            if !preview, case .differentInstall(let peers) = runningConflict {
                HStack(alignment: .center, spacing: 10) {
                    PreferenceHint(
                        tr("检测到另有 \(peers.count) 个其他位置的 StarDive 正在运行，可能导致系统权限开关不生效。",
                           "Another copy of StarDive is running from a different location, which can stop permissions from taking effect."),
                        color: P.hold
                    )
                    Spacer(minLength: 8)
                    Button(tr("关闭旧副本", "Quit other copy")) {
                        AppInstallLifecycle.terminateOtherCopies()
                        runningConflict = AppInstallLifecycle.currentRunningConflict()
                    }
                    .buttonStyle(SeedSecondaryButton())
                }
            }

            if !preview, case .needsMoveToApplications(_, let targetPath) = installStatus {
                HStack(alignment: .center, spacing: 10) {
                    PreferenceHint(
                        tr("当前未从「应用程序」文件夹运行，可能导致权限无法持久保存。",
                           "StarDive is not running from Applications, which can keep macOS permissions from sticking."),
                        color: P.hold
                    )
                    Spacer(minLength: 8)
                    Button(tr("移到应用程序并重启", "Move to Applications")) {
                        AppInstallLifecycle.moveToApplicationsAndRelaunch(targetPath: targetPath)
                    }
                    .buttonStyle(SeedSecondaryButton())
                }
            }

            permissionRow(tr("屏幕录制", "Screen Recording"), granted.screenRecordingWorks) {
                PermissionsModel.open("Privacy_ScreenCapture")
            }
            permissionRow(controlName, granted.accessibility) {
                PermissionsModel.open("Privacy_Accessibility")
            }
            if !preview, let note = ControlPermission.displayNote() {
                PreferenceHint(note)
            }
            if let stale = InputReadiness.staleGrantNote(granted) {
                PreferenceHint(
                    tr("如果系统设置里「\(controlName)」或「屏幕录制」已经打开但仍显示未授权，通常是旧版本权限记录冲突。可点击下方按钮重置旧记录并重新打开系统设置。",
                       stale),
                    color: P.hold
                )
                if !preview && !missingResettable.isEmpty {
                    HStack(spacing: 14) {
                        Button(resettingPermissions
                               ? tr("正在重置权限…", "Resetting permissions…")
                               : tr("重置旧权限并重开设置", "Reset stale permission & open Settings")) {
                            resetStalePermissions(missingResettable)
                        }
                        .buttonStyle(SeedSecondaryButton())
                        .disabled(resettingPermissions)

                        Button(tr("在访达中显示 StarDive", "Reveal StarDive in Finder")) {
                            PermissionActions.revealAppInFinder()
                        }
                        .buttonStyle(SeedActionLink())
                    }
                }
            }
            if let note = permissionActionNote {
                PreferenceHint(note, color: permissionActionIsError ? P.danger : P.ink2)
            }
            permissionRow(tr("麦克风", "Microphone"), preview ? granted.microphone == .allowed : mic.status == .authorized,
                          request: preview ? granted.microphone == .notAsked : mic.status == .notDetermined) {
                Task { await mic.resolve { PermissionsModel.open("Privacy_Microphone") } }
            }
            .disabled(mic.requesting)
        }
        .onAppear {
            guard !preview else { return }
            perms.poll()
            mic.refresh()
            refreshInstallState()
        }
        .onDisappear {
            guard !preview else { return }
            perms.stopPolling()
        }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            guard !preview else { return }
            perms.refresh()
            mic.refresh()
            refreshInstallState()
        }
    }

    private func refreshInstallState() {
        installStatus = AppInstallLifecycle.currentInstallStatus()
        runningConflict = AppInstallLifecycle.currentRunningConflict()
    }

    private func resetStalePermissions(_ kinds: [PermissionKind]) {
        guard !resettingPermissions, !kinds.isEmpty else { return }
        resettingPermissions = true
        permissionActionNote = nil
        permissionActionIsError = false
        let firstName = kinds[0].displayName()
        let includesScreen = kinds.contains(.screenRecording)
        PermissionActions.resetPermissions(kinds, reopenPane: kinds[0].settingsPane) { outcome in
            resettingPermissions = false
            perms.refresh()
            switch outcome {
            case .succeeded:
                permissionActionIsError = false
                if includesScreen && kinds.count == 1 {
                    permissionActionNote = tr(
                        "已清除旧记录并重新打开「\(firstName)」，开启后请退出并重新打开 StarDive。",
                        "Cleared the stale entry and reopened \(firstName). After turning it on, quit and reopen StarDive."
                    )
                } else {
                    permissionActionNote = tr(
                        "已清除旧记录并重新打开「\(firstName)」，请在列表中打开 StarDive 开关。",
                        "Cleared the stale entry and reopened \(firstName). Turn on StarDive in the list."
                    )
                }
            case .cancelled:
                permissionActionIsError = false
                permissionActionNote = tr("已取消重置权限。", "Permission reset was cancelled.")
            case .invalidBundleID:
                permissionActionIsError = true
                permissionActionNote = tr(
                    "无法识别当前应用包标识，请在访达中确认从「应用程序」里的 StarDive.app 启动。",
                    "Could not read this app's bundle identifier. Launch StarDive.app from Applications and try again."
                )
            case .failed(let message):
                permissionActionIsError = true
                let detail = message.isEmpty ? "" : "（\(message)）"
                permissionActionNote = tr(
                    "未能自动重置旧记录\(detail)。请点击「在访达中显示 StarDive」，在系统设置中用左下角减号移除旧条目后重新拖入。",
                    "Could not reset automatically\(message.isEmpty ? "" : " (\(message))"). Reveal StarDive in Finder, remove the old entry with -, and add this copy."
                )
            }
        }
    }

    var memorySection: some View {
        PreferenceGroup(tr("本机记忆", "Memory"), icon: "clock.arrow.circlepath") {
            PreferenceSwitch(tr("记住最近的任务和偏好", "Remember recent tasks and preferences"),
                             tr("保存在 ~/.stardive/memory.json。使用远程模型时，记忆摘要也会随请求发送。",
                                "Stored in ~/.stardive/memory.json, readable by you. A short summary is included in each request to your model."), $state.companion.memoryEnabled)
            if memoryContents.isEmpty { PreferenceHint(tr("还没有保存的记忆。", "Nothing remembered yet.")) }
            ForEach(memoryContents.preferences) { entry in
                PreferenceRow(tr("偏好", "Preference")) {
                    Text(entry.text).font(T.callout).lineLimit(2).textSelection(.enabled)
                    Button {
                        state.removeMemoryPreference(id: entry.id)
                        memoryContents = state.memory.load()
                    } label: {
                        Image(systemName: "xmark").font(.system(size: 11, weight: .semibold))
                    }
                    .buttonStyle(SeedIconButton(size: 22))
                    .accessibilityLabel(tr("删除这条偏好", "Remove preference"))
                    .help(tr("删除这条偏好", "Remove preference"))
                }
            }
            ForEach(memoryContents.tasks) { entry in
                PreferenceRow(tr("任务", "Task")) {
                    Text(entry.text).font(T.callout).lineLimit(1).truncationMode(.middle).textSelection(.enabled)
                    Button {
                        state.removeMemoryTask(id: entry.id)
                        memoryContents = state.memory.load()
                    } label: {
                        Image(systemName: "xmark").font(.system(size: 11, weight: .semibold))
                    }
                    .buttonStyle(SeedIconButton(size: 22))
                    .accessibilityLabel(tr("删除这条任务记录", "Remove task memory"))
                    .help(tr("删除这条任务记录", "Remove task memory"))
                }
            }
            HStack(spacing: 8) {
                TextField(tr("添加一条偏好，例如：默认用中文回复", "Add a preference, e.g. Always reply concisely"), text: $memoryPreferenceDraft)
                    .textFieldStyle(.roundedBorder)
                    .onSubmit { saveMemoryPreference() }
                Button(tr("添加", "Add")) { saveMemoryPreference() }
                    .disabled(memoryPreferenceDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
            if let memoryDraftError { PreferenceHint(memoryDraftError, color: P.danger) }
            Button(tr("清空记忆", "Clear memory")) {
                state.clearMemory()
                memoryContents = state.memory.load()
                memoryDraftError = nil
            }.disabled(memoryContents.isEmpty)
        }.onAppear { if !preview { memoryContents = state.memory.load() } }
    }

    private func saveMemoryPreference() {
        let trimmed = memoryPreferenceDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        if state.addMemoryPreference(trimmed) {
            memoryPreferenceDraft = ""
            memoryDraftError = nil
            memoryContents = state.memory.load()
        } else {
            memoryDraftError = tr("包含疑似密钥或密码，未保存。", "Looks like a secret or password; not saved.")
        }
    }

    var appNotesSection: some View {
        PreferenceGroup(tr("单个应用的备注", "Notes for one app"), icon: "note.text") {
            PreferenceHint(tr("例如，只在邮件应用里使用指定的签名。备注无法绕过操作确认。", "For example, use a signature only in Mail. Notes cannot disable confirmations."))
            PreferenceHint(appNotesDisclosure)
            if !appNotes.answer.enabled { PreferenceHint(tr("服务已通过 app_notes = false 停用备注，不会发送。", "Notes are off (app_notes = false). None are sent.")) }
            ForEach(appNotes.answer.appNames, id: \.self) { app in
                PreferenceRow(app) {
                    VStack(alignment: .leading, spacing: 2) {
                        // Never key by the text. A duplicate-ID diagnostic would quote a private note.
                        ForEach(Array((appNotes.answer.apps[app] ?? []).enumerated()), id: \.offset) { _, line in
                            Text(line).font(T.callout).lineLimit(2).textSelection(.enabled)
                        }
                    }
                    Button(tr("移除","Remove")) { removeNotesApp = app }.disabled(appNotes.working)
                }
            }
            PreferenceRow(tr("应用", "App")) {
                Picker(tr("应用", "App"), selection: $noteApp) {
                    Text(tr("选择正在运行的应用", "Choose a running app")).tag("")
                    ForEach(appNotes.choices, id: \.self) { Text($0).tag($0) }
                }.seedPicker(tr("应用", "App"), value: noteApp.isEmpty ? tr("选择正在运行的应用", "Choose a running app") : noteApp).frame(width: 240)
            }
            HStack {
                TextField(tr("单行备注，最多 200 字", "One line, up to 200 characters"), text: $noteText).modifier(SeedField())
                Button(tr("添加", "Add note")) {
                    appNotes.add(app: noteApp, note: noteText) { ok in if ok { noteText = "" } }
                }.disabled(appNotes.working || noteApp.isEmpty || noteText.trimmingCharacters(in: .whitespaces).isEmpty)
            }
            if let why = appNotes.error { PreferenceHint(why, color: P.danger) }
        }
        .confirmationDialog(
            tr("删除 \(removeNotesApp ?? "此应用") 的所有备注？", "Remove all notes for \(removeNotesApp ?? "this app")?"),
            isPresented: Binding(get: { removeNotesApp != nil }, set: { if !$0 { removeNotesApp = nil } }),
            titleVisibility: .visible
        ) {
            Button(tr("删除所有备注", "Remove all notes"), role: .destructive) {
                if let app = removeNotesApp { appNotes.remove(app: app) }
                removeNotesApp = nil
            }
            Button(tr("取消", "Cancel"), role: .cancel) { removeNotesApp = nil }
        } message: {
            Text(tr("删除后无法恢复。", "Every note for this app will be deleted. This cannot be undone."))
        }.onAppear {
            guard !preview else { return }
            appNotes.refreshChoices()
            appNotes.refresh()
        }
    }

    @ViewBuilder var about: some View {
        HStack(spacing: 14) {
            SeedMark(size: 90)
            VStack(alignment: .leading, spacing: 10) {
                SeedWordmark(size: 23)
                Text(tr("版本 \(StarDive.version)", "Version \(StarDive.version)")).font(T.mono).foregroundStyle(P.ink2)
                Text(tr("用语音或文字，和模型一起操作桌面。", "Work on your desktop with voice and text.")).font(T.callout)
            }
            Spacer()
        }.padding(.horizontal, 32).padding(.vertical, 17).frame(maxWidth: .infinity).seedSurface(fill: P.tint)
        PreferenceGroup(tr("许可与致谢", "License and acknowledgements"), icon: "doc.plaintext") {
            PreferenceHint(tr("StarDive 采用 PolyForm Noncommercial 许可。上游项目及第三方组件遵循各自许可。",
                              "StarDive uses the PolyForm Noncommercial license. Upstream and third-party components retain their licenses."))
            HStack(spacing: 22) {
                Link(tr("项目主页", "Project"), destination: URL(string: "https://github.com/starixs/StarDive")!)
                Link(tr("许可与来源", "Credits and licenses"), destination: URL(string: "https://github.com/starixs/StarDive/blob/main/NOTICE.md")!)
            }.buttonStyle(SeedActionLink())
        }
        PreferenceGroup(tr("故障诊断", "Troubleshooting"), icon: "waveform.path.ecg") {
            PreferenceHint(tr("报告包含应用和系统版本、模式、模型名、权限和密钥是否已配置、最近任务状态以及错误日志。排除密钥内容、请求正文和屏幕画面。复制后请先检查再分享。", DiagnosticReport.contents))
            HStack {
                Button(tr("复制诊断报告", "Copy diagnostic report")) {
                    reportNote = state.pasteboard.write(state.diagnosticReport()) ? tr("已复制", "Copied") : tr("复制失败", "Could not copy")
                }
                if let reportNote { PreferenceHint(reportNote) }
            }
        }
    }
}

struct PermissionSettingRow: View {
    let name: String
    let allowed: Bool
    let request: Bool
    let action: () -> Void

    var body: some View {
        let status = allowed ? tr("已授权", "Allowed") : tr("未授权", "Not granted")
        let title = request ? tr("允许", "Allow") : tr("系统设置", "System Settings")
        return PreferenceRow(name) {
            StatusTag(text: status, color: allowed ? P.success : P.hold)
                .accessibilityHidden(true)
            Button(title, action: action)
                .accessibilityLabel(name + " " + title)
                .accessibilityValue(status)
        }
    }
}
