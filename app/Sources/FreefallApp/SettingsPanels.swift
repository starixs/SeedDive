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
                             tr("仅检查新版本，下载前会先询问。", "Notifies on new releases; never downloads without asking."), $state.updateDaily)
            PreferenceRow(tr("软件更新", "Software update")) {
                HStack(spacing: 8) {
                    Text("v\(StarDive.version)")
                        .font(T.mono)
                        .foregroundStyle(P.ink3)
                    Button(state.updateActionTitle) {
                        state.checkForUpdates()
                    }
                    .disabled(!state.updateMenuEnabled)
                }
            }
            if let note = state.updateNote {
                PreferenceHint(note, color: P.accent)
            }
            if let old = state.updateRollbackVersion {
                Button(tr("退回 StarDive \(old)…", "Go back to StarDive \(old)…")) {
                    state.rollbackUpdate()
                }
                .buttonStyle(SeedActionLink())
                .disabled(!state.updateMenuEnabled)
            }
        }
        .onAppear {
            guard !preview else { return }
            launchAtLogin = state.loginItem.isOn
            launchNote = state.loginItem.note
        }
    }

    @ViewBuilder var shortcuts: some View {
        let useTalk = state.usesPushToTalkShortcut
        if !useTalk {
            PreferenceGroup(tr("收音与任务开关", "Voice & task switches"), icon: "mic") {
                PreferenceRow(tr("唤醒 / 暂停 / 恢复收音", "Wake / Mute / Unmute mic")) {
                    ShortcutRecorder(current: state.companion.voiceToggle, others: [state.companion.taskToggle], clearable: true, allowLeftShiftOnly: true) {
                        state.companion.voiceToggle = $0
                    }
                }
                if let note = state.voiceShortcutNote { PreferenceHint(note, color: P.danger) }
                PreferenceHint(tr("待命按一次开麦；收音中只关麦（不中断任务，空闲未说完的音频直接丢弃）；静音中只开麦。打开 StarDive 时优先覆盖其他应用，右 Shift 仍可正常输入大写字母。",
                                  "Press while idle to open the mic, while listening to mute without interrupting tasks (unfinished idle speech is discarded), or while muted to unmute. Takes priority while StarDive is open; Right Shift still types capitals."))
                PreferenceRow(tr("停止任务（不影响收音）", "Stop task (keeps mic state)")) {
                    ShortcutRecorder(current: state.companion.taskToggle, others: [state.companion.voiceToggle], clearable: true, allowLeftShiftOnly: true) {
                        state.companion.taskToggle = $0
                    }
                }
                if let note = state.taskShortcutNote { PreferenceHint(note, color: P.danger) }
                PreferenceHint(tr("仅停止正在执行的任务，不改变麦克风静音状态。",
                                  "Stops only the running task without changing microphone mute state."))
                if state.companion.voiceToggle != .defaultVoiceToggle || state.companion.taskToggle != .defaultTaskToggle {
                    Button(tr("恢复默认（\(Shortcut.defaultVoiceToggle.display) / \(Shortcut.defaultTaskToggle.display)）",
                              "Restore defaults (\(Shortcut.defaultVoiceToggle.display) / \(Shortcut.defaultTaskToggle.display))")) {
                        state.companion.voiceToggle = .defaultVoiceToggle
                        state.companion.taskToggle = .defaultTaskToggle
                    }
                    .buttonStyle(SeedActionLink())
                }
            }
            PreferenceGroup(tr("结束本轮", "End turn"), icon: "stop.circle") {
                PreferenceRow(tr("结束本轮（停止任务并关麦）", "End turn (stop task & mute)")) {
                    StopShortcutHint()
                }
                PreferenceRow(tr("提交指令 / 取消", "Submit command / Cancel")) {
                    SeedKeycap(text: "Return"); SeedKeycap(text: "Esc")
                }
                if let key = state.workingVoiceToggleShortcut {
                    PreferenceHint(tr("静音后小岛片刻后会自动收起；按 \(key.display) 即可随时唤醒并开麦。",
                                      "The island hides shortly after muting; press \(key.display) anytime to wake and open the mic."))
                }
            }
        } else {
            let openOthers: [Shortcut?] = [state.companion.talk, state.companion.stop, state.companion.voiceToggle, state.companion.taskToggle]
            let voiceOthers: [Shortcut?] = [state.companion.talk, state.companion.stop, state.companion.open, state.companion.taskToggle]
            let taskOthers: [Shortcut?] = [state.companion.talk, state.companion.stop, state.companion.open, state.companion.voiceToggle]
            let stopOthers: [Shortcut?] = [state.companion.talk, state.companion.open, state.companion.voiceToggle, state.companion.taskToggle]
            PreferenceGroup(tr("唤起与输入", "Start and talk"), icon: "mic") {
                PreferenceRow(tr("按住说话", "Push to talk")) {
                    ShortcutRecorder(current: state.companion.talk, others: [state.companion.stop, state.companion.open, state.companion.voiceToggle, state.companion.taskToggle], clearable: false) {
                        if let shortcut = $0 { state.companion.talk = shortcut }
                    }
                }
                PreferenceRow(tr("打开指令框", "Open the command box")) {
                    ShortcutRecorder(current: state.companion.open, others: openOthers, clearable: true) {
                        state.companion.open = $0
                    }
                }
                if let note = state.openShortcutNote { PreferenceHint(note, color: P.danger) }
                PreferenceRow(tr("唤醒 / 暂停 / 恢复收音", "Wake / Mute / Unmute mic")) {
                    ShortcutRecorder(current: state.companion.voiceToggle, others: voiceOthers, clearable: true, allowLeftShiftOnly: true) {
                        state.companion.voiceToggle = $0
                    }
                }
                if let note = state.voiceShortcutNote { PreferenceHint(note, color: P.danger) }
                PreferenceRow(tr("停止任务（不影响收音）", "Stop task (keeps mic state)")) {
                    ShortcutRecorder(current: state.companion.taskToggle, others: taskOthers, clearable: true, allowLeftShiftOnly: true) {
                        state.companion.taskToggle = $0
                    }
                }
                if let note = state.taskShortcutNote { PreferenceHint(note, color: P.danger) }
                if state.companion.talk != .defaultTalk {
                    Button(tr("恢复为 ⌃Space", "Restore ⌃Space")) { state.companion.talk = .defaultTalk }.buttonStyle(SeedActionLink())
                }
            }
            PreferenceGroup(tr("中断与取消", "Stop and dismiss"), icon: "stop.circle") {
                PreferenceRow(tr("结束本轮（停止任务并关麦）", "End turn (stop task & mute)")) {
                    StopShortcutHint()
                }
                PreferenceRow(tr("另一组停止快捷键", "Also stop with")) {
                    ShortcutRecorder(current: state.companion.stop, others: stopOthers, clearable: true) {
                        state.companion.stop = $0
                    }
                }
                PreferenceRow(tr("提交指令 / 取消", "Submit command / Cancel")) {
                    SeedKeycap(text: "Return"); SeedKeycap(text: "Esc")
                }
                if let note = state.shortcutNote { PreferenceHint(note, color: P.danger) }
            }
        }
    }

    var captureNote: String {
        if state.linkedDisplays != nil {
            let scope = tr("仅操作屏可接收输入。参考屏的可见内容可能发给所选模型。镜像共享同一画面，麦克风只采集一次。",
                           "Only the input display accepts actions. The selected model can see reference screens. Mirrors share a view and the microphone is captured once.")
            return state.liveAudioNote + " " + scope
        }
        if state.usesSeedRealtime || state.hostedSkydive {
            let scope = state.captureMode == .app
                ? tr("只共享所选应用，其他区域会遮黑。", "Only the selected app is shared. Other areas are blacked out.")
                : tr("画面附带屏幕布局和屏内鼠标位置，其他屏幕不传画面。", "Frames include display layout and pointer position on this screen. Other screens stay private.")
            return state.liveAudioNote + " " + scope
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
        permissionsSection
        PreferenceGroup(tr("共享范围", "Sharing scope"), icon: "rectangle.on.rectangle") {
            SharingControls(state: state, apps: apps) {
                if !preview { apps = Self.appChoices(state.privateApp) }
            }
            HStack(spacing: 12) {
                Label(state.sendingText, systemImage: state.captureMode == .app ? "lock" : "display")
                    .font(T.label).foregroundStyle(P.accent)
                Spacer(minLength: 8)
                Button(tr("数据说明…", "Data details…")) {
                    guard !preview else { return }
                    showSharingDetails.toggle()
                }
                .buttonStyle(SeedActionLink())
                .popover(isPresented: $showSharingDetails, arrowEdge: .bottom) {
                    VStack(alignment: .leading, spacing: 12) {
                        Text(tr("数据与共享说明", "Sharing & data details"))
                            .font(T.section).foregroundStyle(P.ink)
                        SeedInsetDivider()
                        PreferenceHint(state.disclosureText)
                        PreferenceHint(captureNote)
                        if appNotes.answer.enabled, !appNotes.answer.apps.isEmpty {
                            PreferenceHint(appNotesDisclosure)
                        }
                    }
                    .padding(16)
                    .frame(width: 380, alignment: .leading)
                    .background(P.elevated)
                }
            }
            PreferenceSwitch(tr("让模型看到 StarDive", "Show StarDive to the model"),
                             tr("关闭后，模型看不到浮层与指针。", "When off, the model cannot see overlays or the pointer."), $state.letModelSeeFreefall)
        }.onAppear { apps = preview ? ["Notes", "Safari"] : Self.appChoices(state.privateApp) }
        memorySection
        appNotesSection
    }

    static func appChoices(_ saved: String) -> [String] {
        var names = AppState.shareableApps()
        if !saved.isEmpty, !names.contains(saved) { names.insert(saved, at: 0) }
        return names
    }

    static func appSelectOptions(apps: [String], emptyTitle: String, selection: String) -> [SeedSelectOption<String>] {
        guard !apps.isEmpty || !selection.isEmpty else { return [] }
        return [SeedSelectOption("", title: emptyTitle)] + apps.map { SeedSelectOption($0, title: $0) }
    }

    func permissionRow(_ kind: PermissionKind, _ ok: Bool, request: Bool = false, sawFrame: Bool = false, emphasized: Bool = false, action: @escaping () -> Void) -> some View {
        PermissionSettingRow(name: kind.displayName(), allowed: ok, request: request, sawFrame: sawFrame,
                             repair: state.permissionRepairs[kind], emphasized: emphasized, action: action)
    }

    var permissionsSection: some View {
        PreferenceGroup(tr("系统权限", "Permissions"), icon: "hand.raised") {
            let granted = perms.grants ?? state.currentPermissions()
            let refused = state.screenCaptureRefused
            let missingResettable = PermissionRecovery.missingResettablePermissions(from: granted, screenCaptureRefused: refused)
            let screenOK = granted.screenRecording && !refused
            let micOK = granted.microphone == .allowed || (!preview && mic.status == .authorized)
            let micRequest = preview ? granted.microphone == .notAsked : (perms.grants != nil ? granted.microphone == .notAsked : mic.status == .notDetermined)
            let focus = PermissionFocus.rows([granted.accessibility, screenOK, micOK])

            if !preview, case .differentInstall(let peers) = runningConflict {
                SeedCard(padding: 10, fill: P.warning, border: P.hold.opacity(0.32)) {
                    HStack(alignment: .center, spacing: 10) {
                        Label(tr("另有 \(peers.count) 个其他位置副本正在运行", "\(peers.count) other copy running elsewhere"),
                              systemImage: "exclamationmark.triangle.fill")
                            .font(T.callout.weight(.medium))
                            .foregroundStyle(P.hold)
                        Spacer(minLength: 8)
                        Button(tr("关闭旧副本", "Quit other copy")) {
                            AppInstallLifecycle.terminateOtherCopies()
                            runningConflict = AppInstallLifecycle.currentRunningConflict()
                        }
                        .buttonStyle(SeedSecondaryButton())
                    }
                }
            }

            if !preview, case .needsMoveToApplications(_, let targetPath) = installStatus {
                SeedCard(padding: 10, fill: P.warning, border: P.hold.opacity(0.32)) {
                    HStack(alignment: .center, spacing: 10) {
                        Label(tr("未从「应用程序」文件夹运行", "Not running from Applications"),
                              systemImage: "exclamationmark.triangle.fill")
                            .font(T.callout.weight(.medium))
                            .foregroundStyle(P.hold)
                        Spacer(minLength: 8)
                        Button(tr("移到应用程序", "Move to Applications")) {
                            state.performRelaunch {
                                AppInstallLifecycle.moveToApplicationsAndRelaunch(targetPath: targetPath)
                            }
                        }
                        .disabled(state.recordingOrSaving)
                        .buttonStyle(SeedSecondaryButton())
                    }
                }
            }

            if !preview, let resumed = state.resumedPermissionFlow {
                if resumed.pendingKind.isGranted(in: granted, screenCaptureRefused: refused) {
                    let doneCount = [granted.accessibility, screenOK, micOK].filter { $0 }.count
                    let resumeText: String = {
                        if let next = resumed.nextMissing(in: granted, screenCaptureRefused: refused) {
                            return tr(
                                "「\(resumed.pendingKind.displayName())」已生效，点击下方继续完成「\(next.displayName())」（\(doneCount)/3）",
                                "\(resumed.pendingKind.displayName()) is active. Continue with \(next.displayName()) below (\(doneCount)/3)."
                            )
                        }
                        return tr("全部 3 项系统权限已就绪。", "All 3 macOS permissions are ready.")
                    }()
                    Label(resumeText, systemImage: "checkmark.circle.fill")
                        .font(.system(.callout, weight: .medium))
                        .foregroundStyle(P.success)
                        .fixedSize(horizontal: false, vertical: true)
                } else {
                    PermissionRelaunchStaleBanner(state: state, kind: resumed.pendingKind)
                }
            }

            permissionRow(.accessibility, granted.accessibility, emphasized: focus[0] == .current) {
                guard !preview else { return }
                openSettingsPermissionWithGuide(.accessibility)
            }
            .disabled(state.resettingPermission)
            if !preview, let note = ControlPermission.displayNote() {
                PreferenceHint(note)
            }
            PermissionSettingRow(name: PermissionKind.screenRecording.displayName(),
                                 allowed: screenOK, request: false,
                                 sawFrame: !granted.screenRecording && InputReadiness.framesSeen(lastFrame: state.permissionFrame),
                                 repair: refused ? .manual : state.permissionRepairs[.screenRecording],
                                 emphasized: focus[1] == .current) {
                guard !preview else { return }
                openSettingsPermissionWithGuide(.screenRecording)
            }
            .disabled(state.resettingPermission)
            permissionRow(.microphone, micOK, request: micRequest, emphasized: focus[2] == .current) {
                guard !preview else { return }
                openSettingsPermissionWithGuide(.microphone)
            }
            .disabled(mic.requesting)
            if state.canReconnectCapture(granted) {
                PreferenceRow(tr("验证录屏状态", "Verify screen capture")) {
                    Button(tr("验证录屏并连接", "Check and reconnect")) {
                        guard !preview else { return }
                        state.reconnectAfterPermissionCheck()
                    }
                }
            }
            PermissionRepairControls(state: state, missing: missingResettable)
        }
        .onAppear {
            guard !preview else { return }
            perms.poll(state)
            mic.refresh()
            refreshInstallState()
        }
        .onDisappear {
            guard !preview else { return }
            perms.stopPolling()
        }
        .onChange(of: perms.grants?.microphone) { _, _ in
            guard !preview else { return }
            mic.refresh()
        }
        .onChange(of: perms.grants) { _, newGrants in
            guard !preview, let newGrants else { return }
            if newGrants.accessibility && (state.voiceShortcutNote != nil || state.taskShortcutNote != nil) {
                state.shortcutsChanged?()
            }
            if newGrants.accessibility && newGrants.screenRecording && !state.screenCaptureRefused && newGrants.microphone == .allowed {
                state.clearPersistedPermissionFlowResume()
                state.reportActivationFunnel("permissions_granted")
            }
        }
        .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in
            guard !preview else { return }
            perms.refresh()
            mic.refresh()
            refreshInstallState()
        }
    }

    private func openSettingsPermissionWithGuide(_ kind: PermissionKind) {
        switch kind {
        case .accessibility:
            state.rememberPermissionFlowResume(surface: .settings, kind: .accessibility)
            PermissionsModel.open(kind.settingsPane)
            state.showPermissionGuide(.accessibility, false)
        case .screenRecording:
            state.rememberPermissionFlowResume(surface: .settings, kind: .screenRecording)
            state.openScreenRecordingSettings()
            state.showPermissionGuide(.screenRecording, false)
        case .microphone:
            state.resumedPermissionFlow = nil
            Task {
                await mic.resolve { PermissionsModel.open(kind.settingsPane) }
                perms.refresh()
            }
        }
    }

    private func refreshInstallState() {
        installStatus = AppInstallLifecycle.currentInstallStatus()
        runningConflict = AppInstallLifecycle.currentRunningConflict()
    }

    var memorySection: some View {
        PreferenceGroup(tr("本机记忆", "Memory"), icon: "clock.arrow.circlepath") {
            PreferenceSwitch(tr("记住最近的任务和偏好", "Remember recent tasks and preferences"),
                             tr("仅在任务完成后保存在本机", "Saved on this Mac after tasks complete"), $state.companion.memoryEnabled)
            ForEach(memoryContents.preferences) { entry in
                PreferenceRow(tr("偏好", "Preference")) {
                    if editingMemoryID == entry.id {
                        TextField(tr("修改这条偏好", "Edit preference"), text: $editingMemoryDraft)
                            .modifier(SeedField())
                            .onSubmit { commitMemoryEdit(id: entry.id) }
                        Button(tr("保存", "Save")) { commitMemoryEdit(id: entry.id) }
                            .disabled(editingMemoryDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                        Button(tr("取消", "Cancel")) {
                            editingMemoryID = nil
                            editingMemoryDraft = ""
                            memoryDraftError = nil
                        }
                    } else {
                        Text(entry.text).font(T.callout).lineLimit(2).textSelection(.enabled)
                        Button {
                            editingMemoryID = entry.id
                            editingMemoryDraft = entry.text
                            memoryDraftError = nil
                        } label: {
                            Image(systemName: "pencil").font(.system(size: 11, weight: .semibold))
                        }
                        .buttonStyle(SeedIconButton(size: 22))
                        .accessibilityLabel(tr("编辑这条偏好", "Edit preference"))
                        .help(tr("编辑这条偏好", "Edit preference"))
                        Button {
                            state.removeMemoryPreference(id: entry.id)
                            if editingMemoryID == entry.id { editingMemoryID = nil; editingMemoryDraft = "" }
                            memoryContents = state.memory.load()
                        } label: {
                            Image(systemName: "xmark").font(.system(size: 11, weight: .semibold))
                        }
                        .buttonStyle(SeedIconButton(size: 22))
                        .accessibilityLabel(tr("删除这条偏好", "Remove preference"))
                        .help(tr("删除这条偏好", "Remove preference"))
                    }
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
                    .modifier(SeedField())
                    .onSubmit { saveMemoryPreference() }
                Button(tr("添加", "Add")) { saveMemoryPreference() }
                    .disabled(memoryPreferenceDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
            }
            if let memoryDraftError { PreferenceHint(memoryDraftError, color: P.danger) }
            Button(tr("清空记忆", "Clear memory")) {
                state.clearMemory()
                editingMemoryID = nil
                editingMemoryDraft = ""
                memoryContents = state.memory.load()
                memoryDraftError = nil
            }.disabled(memoryContents.isEmpty && !state.companion.memoryEnabled)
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

    private func commitMemoryEdit(id: String) {
        let trimmed = editingMemoryDraft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        if state.updateMemoryPreference(id: id, text: trimmed) {
            editingMemoryID = nil
            editingMemoryDraft = ""
            memoryDraftError = nil
            memoryContents = state.memory.load()
        } else {
            memoryDraftError = tr("偏好未保存。请检查内容和本机存储，或重新打开设置。",
                                  "Could not save this preference. Check the text and local storage, or reopen Settings.")
        }
    }

    var appNotesSection: some View {
        PreferenceGroup(tr("单个应用的备注", "Notes for one app"), icon: "note.text") {
            if !appNotes.answer.enabled { PreferenceHint(tr("服务已停用备注", "Notes disabled by service")) }
            let conflict = noteEdit.conflicts(with: appNotes.answer.apps)
            if conflict {
                PreferenceHint(tr("备注已变更。请复制草稿后重新编辑。", "Notes changed. Copy your draft before editing again."), color: P.danger)
                PreferenceRow(tr("未保存的草稿", "Unsaved draft")) {
                    Text(noteEdit.draft).font(T.callout).textSelection(.enabled)
                    Button(tr("放弃草稿", "Discard draft")) { noteEdit = AppNoteEdit() }
                }
            }
            ForEach(appNotes.answer.appNames, id: \.self) { app in
                let lines = appNotes.answer.apps[app] ?? []
                PreferenceRow(app) {
                    VStack(alignment: .leading, spacing: 6) {
                        // Never key by the text. A duplicate-ID diagnostic would quote a private note.
                        ForEach(Array(lines.enumerated()), id: \.offset) { idx, line in
                            if !conflict && noteEdit.app == app && noteEdit.index == idx {
                                HStack(spacing: 6) {
                                    TextField(tr("修改备注", "Edit note"), text: $noteEdit.draft)
                                        .modifier(SeedField())
                                        .disabled(appNotes.working)
                                        .onSubmit { commitNoteEdit(app: app, index: idx) }
                                    Button(tr("保存", "Save")) { commitNoteEdit(app: app, index: idx) }
                                        .disabled(appNotes.working || noteEdit.draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                                    Button(tr("取消", "Cancel")) {
                                        noteEdit = AppNoteEdit()
                                    }
                                    .disabled(appNotes.working)
                                }
                            } else {
                                HStack(spacing: 6) {
                                    Text(line).font(T.callout).lineLimit(2).textSelection(.enabled)
                                    Spacer(minLength: 4)
                                    Button {
                                        noteEdit = AppNoteEdit(app: app, index: idx,
                                                               version: AppNotes.lineVersion(lines), draft: line)
                                    } label: {
                                        Image(systemName: "pencil").font(.system(size: 11, weight: .semibold))
                                    }
                                    .buttonStyle(SeedIconButton(size: 22))
                                    .disabled(appNotes.working || noteEdit.app != nil)
                                    .accessibilityLabel(tr("编辑这条备注", "Edit note"))
                                    .help(tr("编辑这条备注", "Edit note"))
                                    Button {
                                        let version = AppNotes.lineVersion(lines)
                                        appNotes.removeLine(app: app, index: idx, ifVersion: version) { ok in
                                            noteEdit.didRemove(app: app, index: idx, lines: lines, success: ok)
                                        }
                                    } label: {
                                        Image(systemName: "xmark").font(.system(size: 11, weight: .semibold))
                                    }
                                    .buttonStyle(SeedIconButton(size: 22))
                                    .disabled(appNotes.working)
                                    .accessibilityLabel(tr("删除这条备注", "Remove note"))
                                    .help(tr("删除这条备注", "Remove note"))
                                }
                            }
                        }
                    }
                    if lines.count > 1 {
                        Button(tr("清空", "Clear")) {
                            pendingNoteRemoval = AppNoteRemoval(app: app, lines: lines)
                        }.disabled(appNotes.working)
                    }
                }
            }
            PreferenceRow(tr("应用", "App")) {
                let prompt = tr("选择正在运行的应用", "Choose a running app")
                SeedSelect(
                    tr("应用", "App"),
                    selection: $noteApp,
                    options: Self.appSelectOptions(apps: appNotes.choices, emptyTitle: prompt, selection: noteApp),
                    placeholder: prompt,
                    fallbackTitle: noteApp.isEmpty ? nil : noteApp,
                    emptyText: tr("未检测到正在运行的应用", "No running apps found"),
                    onOpen: { if !preview { appNotes.refreshChoices() } }
                )
                .frame(width: 240)
            }
            HStack {
                TextField(tr("例如：在邮件中使用指定签名（最多 200 字）", "e.g. Use a specific signature in Mail (max 200 chars)"), text: $noteText).modifier(SeedField())
                Button(tr("添加", "Add note")) {
                    appNotes.add(app: noteApp, note: noteText) { ok in if ok { noteText = "" } }
                }.disabled(appNotes.working || noteApp.isEmpty || noteText.trimmingCharacters(in: .whitespaces).isEmpty)
            }
            if let why = appNotes.error { PreferenceHint(why, color: P.danger) }
        }
        .confirmationDialog(
            tr("删除 \(pendingNoteRemoval?.app ?? "此应用") 的所有备注？",
               "Remove all notes for \(pendingNoteRemoval?.app ?? "this app")?"),
            isPresented: Binding(get: { pendingNoteRemoval != nil }, set: { if !$0 { pendingNoteRemoval = nil } }),
            titleVisibility: .visible,
            presenting: pendingNoteRemoval
        ) { removal in
            Button(tr("删除所有备注", "Remove all notes"), role: .destructive) {
                appNotes.remove(removal) { ok in
                    noteEdit.didClear(app: removal.app, success: ok)
                }
                pendingNoteRemoval = nil
            }
            Button(tr("取消", "Cancel"), role: .cancel) { pendingNoteRemoval = nil }
        } message: { _ in
            Text(tr("删除后无法恢复。", "Every note for this app will be deleted. This cannot be undone."))
        }.onAppear {
            guard !preview else { return }
            appNotes.refreshChoices()
            appNotes.refresh()
        }
    }

    private func commitNoteEdit(app: String, index: Int) {
        guard !appNotes.working, noteEdit.app == app, noteEdit.index == index,
              let version = noteEdit.version, !noteEdit.conflicts(with: appNotes.answer.apps) else { return }
        let trimmed = noteEdit.draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        appNotes.update(app: app, index: index, note: trimmed, ifVersion: version) { ok in
            if ok {
                noteEdit = AppNoteEdit()
            }
        }
    }

    @ViewBuilder var about: some View {
        SeedCard(padding: 20) {
            HStack(spacing: 16) {
                SeedMark(size: 64)
                VStack(alignment: .leading, spacing: 6) {
                    Text("StarDive")
                        .font(.system(size: 22, weight: .semibold))
                        .tracking(-0.4)
                        .foregroundStyle(P.ink)
                    Text(tr("版本 \(StarDive.version)", "Version \(StarDive.version)"))
                        .font(T.mono).foregroundStyle(P.ink2)
                    Text(tr("用语音或文字，和模型一起操作桌面。", "Work on your desktop with voice and text."))
                        .font(T.callout).lineSpacing(Theme.Leading.callout).foregroundStyle(P.ink2)
                }
                Spacer()
                Button(state.updateActionTitle) {
                    state.checkForUpdates()
                }
                .disabled(!state.updateMenuEnabled)
            }
        }
        PreferenceGroup(tr("许可与致谢", "License and acknowledgements"), icon: "doc.plaintext") {
            PreferenceRow(tr("许可协议", "License")) {
                Text("PolyForm Noncommercial").font(T.mono).foregroundStyle(P.ink2)
            }
            HStack(spacing: 20) {
                Link(tr("项目主页", "Project"), destination: URL(string: "https://github.com/starixs/StarDive")!)
                Link(tr("许可与来源", "Credits and licenses"), destination: URL(string: "https://github.com/starixs/StarDive/blob/main/NOTICE.md")!)
                Link(tr("私密漏洞报告", "Security advisory"), destination: UserFeedback.GitHub.securityAdvisoryURL)
            }.buttonStyle(SeedActionLink())
        }
        PreferenceGroup(tr("反馈与故障诊断", "Feedback & troubleshooting"), icon: "waveform.path.ecg") {
            HStack(spacing: 12) {
                Button(UserFeedback.prefersOfficialFlow(edition: state.edition)
                       ? tr("提交反馈", "Send feedback")
                       : tr("报告问题或提建议", "Report issue / idea")) {
                    state.showFeedback(UserFeedback.Context(source: .settings))
                }
                .buttonStyle(SeedPrimaryButton())
                Button(tr("复制诊断报告", "Copy diagnostic report")) {
                    reportNote = state.pasteboard.write(state.diagnosticReport()) ? tr("已复制", "Copied") : tr("复制失败", "Could not copy")
                }
                Button(tr("包含哪些内容？", "What’s included?")) {
                    guard !preview else { return }
                    showDiagnosticDetails.toggle()
                }
                .buttonStyle(SeedActionLink())
                .popover(isPresented: $showDiagnosticDetails, arrowEdge: .bottom) {
                    VStack(alignment: .leading, spacing: 12) {
                        Text(tr("诊断报告内容", "Diagnostic report contents"))
                            .font(T.section).foregroundStyle(P.ink)
                        SeedInsetDivider()
                        HStack(alignment: .top, spacing: 10) {
                            StatusTag(text: tr("包含", "Included"), color: P.success, symbol: "checkmark", pillFill: P.positive)
                            Text(tr("应用与系统版本、模式、模型名、权限与配置状态、脱敏的 Agent 调用轨迹与错误日志", "App & OS versions, mode, model, permission status, redacted agent call traces and error logs"))
                                .font(T.callout).foregroundStyle(P.ink).fixedSize(horizontal: false, vertical: true)
                        }
                        HStack(alignment: .top, spacing: 10) {
                            StatusTag(text: tr("不含", "Excluded"), color: P.ink2, symbol: "xmark", pillFill: P.quiet)
                            Text(tr("API 密钥内容、请求正文、屏幕画面", "API keys, prompt text and screenshots"))
                                .font(T.callout).foregroundStyle(P.ink2).fixedSize(horizontal: false, vertical: true)
                        }
                    }
                    .padding(16)
                    .frame(width: 360, alignment: .leading)
                    .background(P.elevated)
                }
                if let reportNote { PreferenceHint(reportNote) }
            }
            if state.canAccessSkydiveReplay {
                SkydiveReplayTools(state: state, busy: voiceBusy)
            }
        }
    }
}

private struct SkydiveReplayTools: View {
    @ObservedObject var state: AppState
    let busy: Bool
    @ViewState private var expanded = false
    @ViewState private var replayError: String?

    private func openReplay(folder: Bool) {
        guard let url = state.replay.destination(folder: folder, root: state.testRoot, saved: state.savedTest), NSWorkspace.shared.open(url) else {
            replayError = folder ? tr("找不到或无法打开本机回放文件夹。", "Could not find or open the local replay folder.")
                                 : tr("无法打开本次回放，请检查回放文件夹。", "Could not open this replay. Check the replay folder.")
            return
        }
        replayError = nil
    }

    var body: some View {
        DisclosureGroup(tr("开发者工具", "Developer tools"), isExpanded: $expanded) {
            if expanded {
                VStack(alignment: .leading, spacing: 10) { controls }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.top, 8)
            }
        }
        .sheet(isPresented: $state.reviewingReplay) {
            VStack {
                DisclosureView(state: state, done: state.finishReplayDisclosure)
                Button(tr("取消录制", "Cancel recording")) { state.reviewingReplay = false }
                    .keyboardShortcut(.cancelAction).padding(.bottom)
            }
        }
    }

    @ViewBuilder private var controls: some View {
        if let issue = state.testIssue { PreferenceHint(issue, color: P.danger) }
        if let run = state.testRun {
            TimelineView(.periodic(from: run.started, by: 1)) { tick in
                Label(tr("本机录制中", "Recording locally") + "  " + run.elapsed(at: tick.date), systemImage: "record.circle.fill")
                    .monospacedDigit().foregroundStyle(P.danger)
            }
            if state.testScope == nil {
                PreferenceHint(tr("画面已暂停。请选择一个屏幕或应用。麦克风仍在本机录制。",
                                  "Screen paused. Select one display or app. The local microphone recording continues."), color: P.hold)
            } else {
                PreferenceHint(state.live
                    ? tr("暂停聆听后，本机仍会录下麦克风和共享画面。", "Pausing listening keeps recording your microphone and shared screen locally.")
                    : tr("聆听已暂停。本机仍在录制麦克风和共享画面。", "Listening is paused. Your microphone and shared screen are still being recorded locally."))
            }
            HStack {
                Button(tr("停止录制", "Stop recording")) { state.stopTestRecording() }
                    .tint(P.danger)
                if state.live {
                    Button(tr("暂停聆听", "Pause listening")) { state.pauseListening() }
                } else if state.localSkydive {
                    Button(tr("恢复聆听", "Resume listening")) { state.setLive(true) }
                        .disabled(state.testScope == nil)
                }
            }
        } else if state.testSave != nil {
            PreferenceHint(tr("正在保存整场回放…", "Saving your recording…"))
        } else {
            HStack {
                if state.savedTest != nil {
                    Button(tr("打开整场回放", "Open full replay")) { openReplay(folder: false) }
                }
                if state.replay.destination(folder: true, root: state.testRoot) != nil {
                    Button(tr("在 Finder 显示回放文件夹", "Show replays in Finder")) { openReplay(folder: true) }
                        .buttonStyle(SeedActionLink())
                }
            }
            if let replayError { PreferenceHint(replayError, color: P.danger) }
            if state.live {
                PreferenceHint(tr("请先暂停当前聆听，再录制新会话。", "Pause listening before recording a new session."))
                Button(tr("暂停聆听", "Pause listening")) { state.pauseListening() }
            } else {
                start
            }
        }
    }

    @ViewBuilder private var start: some View {
        if state.usesSkydive && !state.localSkydive {
            PreferenceHint(tr("录制仅支持由 StarDive 自动启动的本机服务。", "Recording requires the local service started by StarDive."))
        } else if state.startingLocalService {
            PreferenceHint(tr("正在连接桌面服务…", "Connecting to the desktop service…"))
        } else if !state.usesSkydive || state.voiceKeptLocal || state.voiceStaysLocal || !state.keyIsSaved(Bailian.key) {
            PreferenceHint(tr("录制前请先选择「多步任务」、保存千问密钥并允许连续语音。",
                              "To record, select Multi-step tasks, save your Qwen key and allow live voice."))
            Button(tr("前往语音设置", "Open voice settings")) { state.settingsPane = .voice }
                .buttonStyle(SeedActionLink())
        } else {
            PreferenceHint(tr("开始录制会同时开启监听，监听时向千问发送语音和共享画面。本机会持续保存麦克风原声、共享画面、模型收发和操作。停监听、停任务或断线后仍会录，直到你点「停止录制」，同时结束监听。回放可能含敏感内容，不会附在诊断报告中。",
                              "Recording starts live voice. While listening, Qwen receives voice and shared images. This Mac saves microphone audio, shared images, model messages and actions across pauses and reconnects. Stop Recording ends recording and listening. Replays may contain sensitive data and are excluded from diagnostics."))
            PreferenceRow("\(state.mode.title) · \(state.sharingScope)") {
                Button {
                    replayError = nil
                    state.recordSkydive()
                } label: {
                    Label(tr("录制本次实测", "Record this session"), systemImage: "record.circle")
                }.disabled(busy || state.canStop || !state.onboarded || state.firstLook)
            }
        }
    }
}

struct PermissionSettingRow: View {
    let name: String
    let allowed: Bool
    let request: Bool
    var sawFrame = false
    var repair: PermissionRepair?
    var emphasized = false
    let action: () -> Void

    var status: String {
        if allowed { return tr("已授权", "Allowed") }
        if sawFrame { return tr("已收到画面", "Frame received") }
        return repair?.status ?? tr("未授权", "Not granted")
    }

    var body: some View {
        let title = request ? tr("允许", "Allow") : tr("系统设置", "System Settings")
        let value = sawFrame ? tr("已收到画面，权限待核实", "Frame received. Access unconfirmed.") : status
        return PreferenceRow(name) {
            StatusTag(
                text: status,
                color: allowed ? P.success : P.hold,
                symbol: allowed ? "checkmark" : nil,
                pillFill: allowed ? P.positive : P.warning
            )
            .accessibilityHidden(true)
            if emphasized && !allowed {
                Button(action: action) {
                    Text(title).frame(minWidth: 56)
                }
                .buttonStyle(SeedPrimaryButton())
                .accessibilityLabel(name + " " + title)
                .accessibilityValue(value)
            } else {
                Button(action: action) {
                    Text(title).frame(minWidth: 56)
                }
                .accessibilityLabel(name + " " + title)
                .accessibilityValue(value)
            }
        }
    }
}
