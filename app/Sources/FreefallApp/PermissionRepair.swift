import FreefallClient
import FreefallCore
import SwiftUI

/// Repair progress is never evidence of a grant. Only the system checks can
/// turn a permission row green, including after a successful tccutil reset.
enum PermissionRepair {
    case checked, resetting, awaitingGrant, cancelled, failed, manual

    var canReset: Bool { self == .checked || self == .cancelled }
    var needsManualCheckAfterRestart: Bool { self == .awaitingGrant || self == .failed || self == .manual }

    var status: String? {
        switch self {
        case .resetting: tr("正在重置", "Resetting")
        case .awaitingGrant: tr("待核实", "Unconfirmed")
        case .checked, .failed, .manual: tr("未生效", "Not active")
        case .cancelled: nil
        }
    }

    static let refusedKey = "screenCaptureRefusedAfterPreflight"
    static let resumeKey = "permissionsToCheckAfterRestart"
}

extension AppState {
    static var screenPermissionMessage: String {
        tr("当前 StarDive 的录屏权限未生效，请检查授权。", "Screen Recording is unavailable for this copy of StarDive.")
    }

    static var screenStoppedMessage: String {
        tr("屏幕共享已停止。需要继续时，请重新连接。", "Screen sharing stopped. Reconnect to resume.")
    }

    var screenCaptureRefused: Bool { defaults.bool(forKey: PermissionRepair.refusedKey) }
    var needsScreenPermissionHelp: Bool {
        arkCaptureIssue == ScreenCapturer.needsScreenRecording ||
            (answerIsProblem && inputProblem?.id == "screen-recording" && inputProblem?.full == answer)
    }

    var resettingPermission: Bool { permissionRepairs.values.contains(.resetting) }

    /// A stream that failed to start while permission was off does not
    /// recover just because preflight changes. Never reconnect over a task.
    func canReconnectCapture(_ grants: InputReadiness.Permissions) -> Bool {
        grants.screenRecording && grants.accessibility && !grants.screenFramesSeen
            && (status == .connected || (status == .off && needsScreenPermissionHelp))
            && arkCaptureIssue != nil && !canStop && !needsTarget && !needsRaixisSignIn
            && !resettingPermission && disclosureAccepted
    }

    /// Opening settings is separate from requesting authorization. Only an
    /// explicit first-run request may present a recording permission dialog.
    @MainActor
    func openScreenRecordingSettings(
        fromSetup: Bool = false,
        open: @MainActor (Bool, Date?) -> Void = { request, frame in
            PermissionActions.openSettings(for: PermissionKind.screenRecording.settingsPane,
                                           lastScreenFrame: frame, requestScreenRecording: request)
        }
    ) {
        let request = fromSetup && !onboarded && !screenCaptureRefused &&
            permissionRepairs[.screenRecording] == nil && !needsScreenPermissionHelp
        open(request, permissionFrame)
    }

    /// Only the permission panel can explicitly retry a refused capture.
    func reconnectAfterPermissionCheck() {
        guard canReconnectCapture(currentPermissions()) else { return }
        defaults.removeObject(forKey: PermissionRepair.refusedKey)
        barDetail = ""
        connect()
    }

    @MainActor
    func repairPermission(
        _ kind: PermissionKind,
        reset: (PermissionKind, @escaping @MainActor (PermissionRecovery.ResetOutcome) -> Void) -> Void = PermissionActions.resetPermission,
        reopen: @escaping @MainActor (PermissionKind, Date?) -> Void = { kind, frame in
            PermissionActions.openSettings(for: kind.settingsPane, forcePrompt: true, lastScreenFrame: frame)
        }
    ) {
        // A poll or another window may have changed the result since the button was drawn.
        guard !resettingPermission, permissionRepairs[kind]?.canReset != false,
              PermissionRecovery.missingResettablePermissions(from: currentPermissions()).contains(kind) else { return }
        permissionRepairs[kind] = .resetting
        reset(kind) { [weak self] outcome in
            guard let self else { return }
            switch outcome {
            case .succeeded:
                self.permissionRepairs[kind] = .awaitingGrant
                let current = self.currentPermissions()
                if kind == .accessibility ? current.accessibility : current.screenRecording {
                    self.finishPermissionRepair(kind)
                    return
                }
                // macOS can ask the user to quit and reopen from its own dialog.
                self.rememberPermissionRepairs()
                reopen(kind, self.permissionFrame)
            case .cancelled:
                self.permissionRepairs[kind] = .cancelled
            case .failed, .invalidBundleID:
                self.permissionRepairs[kind] = .failed
            }
        }
    }

    /// Store only service names. An empty list is an explicit restart to recheck
    /// the switches without first clearing any entries.
    func rememberPermissionRepairs(restarting: Bool = false) {
        let pending = permissionRepairs.filter { $0.value.needsManualCheckAfterRestart }
        if restarting || !pending.isEmpty {
            defaults.set(pending.keys.map(\.rawValue), forKey: PermissionRepair.resumeKey)
        } else {
            defaults.removeObject(forKey: PermissionRepair.resumeKey)
        }
    }

    func finishPermissionRepair(_ kind: PermissionKind) {
        guard let prior = permissionRepairs[kind], prior != .resetting else { return }
        permissionRepairs[kind] = nil
        if prior.needsManualCheckAfterRestart, defaults.object(forKey: PermissionRepair.resumeKey) != nil {
            rememberPermissionRepairs()
        }
    }

    /// Consume once. A failed recheck leads to manually adding this exact
    /// copy, never to an automatic reset, permission request or restart.
    func resumePermissionRepairs() -> Bool {
        guard let saved = defaults.stringArray(forKey: PermissionRepair.resumeKey) else { return false }
        defaults.removeObject(forKey: PermissionRepair.resumeKey)
        for kind in PermissionRecovery.missingResettablePermissions(from: currentPermissions()) {
            permissionRepairs[kind] = saved.contains(kind.rawValue) ? .manual : .checked
        }
        return true
    }

    /// Persist the active permissions surface before handing off to System Settings so
    /// macOS "Quit & Reopen" brings the user right back to the exact step.
    func rememberPermissionFlowResume(
        surface: PermissionFlowResume.Surface,
        kind: PermissionKind,
        now: TimeInterval = Date().timeIntervalSinceReferenceDate
    ) {
        let resume = PermissionFlowResume(surface: surface, pendingKind: kind, savedAt: now)
        defaults.set(resume.encoded(), forKey: PermissionFlowResume.storageKey)
        defaults.synchronize()
        resumedPermissionFlow = nil
    }

    func clearPersistedPermissionFlowResume() {
        defaults.removeObject(forKey: PermissionFlowResume.storageKey)
    }

    func clearPermissionFlowResume() {
        clearPersistedPermissionFlowResume()
        resumedPermissionFlow = nil
    }

    /// Consume once on launch after macOS "Quit & Reopen".
    @discardableResult
    func consumePermissionFlowResume(
        now: TimeInterval = Date().timeIntervalSinceReferenceDate
    ) -> PermissionFlowResume? {
        guard let raw = defaults.dictionary(forKey: PermissionFlowResume.storageKey) else { return nil }
        defaults.removeObject(forKey: PermissionFlowResume.storageKey)
        let decoded = PermissionFlowResume.decode(from: raw, now: now)
        resumedPermissionFlow = decoded
        return decoded
    }
}

/// Compact entry on the primary permissions view. All troubleshooting copy and
/// repair actions live inside `PermissionRepairSheet` so the first-time setup
/// screen stays clean.
struct PermissionRepairControls: View {
    @ObservedObject var state: AppState
    let missing: [PermissionKind]
    @Environment(\.onboardingStatic) private var preview
    @ViewState private var showSheet = false

    private var activeSummary: (text: String, color: Color, fill: Color)? {
        if state.resettingPermission {
            return (tr("正在重置权限…", "Resetting permission…"), P.ink2, P.quiet)
        }
        for kind in missing {
            switch state.permissionRepairs[kind] {
            case .awaitingGrant:
                return (tr("「\(kind.displayName())」待核实", "\(kind.displayName()) unconfirmed"), P.hold, P.warning)
            case .failed:
                return (tr("「\(kind.displayName())」重置失败", "Couldn’t reset \(kind.displayName())"), P.danger, P.negative)
            case .manual:
                return (tr("「\(kind.displayName())」仍未生效", "\(kind.displayName()) still inactive"), P.hold, P.warning)
            default:
                continue
            }
        }
        return nil
    }

    var body: some View {
        if !missing.isEmpty || state.screenCaptureRefused {
            HStack(spacing: 12) {
                if let summary = activeSummary {
                    StatusTag(text: summary.text, color: summary.color, pillFill: summary.fill)
                }
                Button(activeSummary == nil
                       ? tr("授权未生效？排查与修复…", "Access not working? Troubleshoot…")
                       : tr("查看排查与修复…", "Troubleshoot & repair…")) {
                    guard !preview else { return }
                    showSheet = true
                }
                .buttonStyle(SeedActionLink())
                .obControl(tr("排查与修复系统权限", "Troubleshoot and repair permissions"),
                           hint: tr("打开排查窗口，查看当前应用路径、重启检查或重置旧权限。", "Opens troubleshooting steps to restart, reveal this app or reset stale permissions."))
                Spacer(minLength: 0)
            }
            .sheet(isPresented: $showSheet) {
                PermissionRepairSheet(state: state, missing: missing) {
                    showSheet = false
                }
            }
        }
    }
}

/// Interactive repair sheet for stale or non-responsive macOS permissions:
/// per-permission status + reset/open actions, paired with a 3-step actionable checklist.
struct PermissionRepairSheet: View {
    @ObservedObject var state: AppState
    let missing: [PermissionKind]
    var close: () -> Void = {}
    @Environment(\.onboardingStatic) private var preview
    @ViewState private var restartFailed = false

    private var affected: [PermissionKind] {
        if !missing.isEmpty { return missing }
        return state.screenCaptureRefused ? [.screenRecording] : []
    }

    private var primaryKind: PermissionKind {
        affected.first ?? .screenRecording
    }

    private func repairBadge(for kind: PermissionKind) -> (text: String, color: Color, fill: Color) {
        switch state.permissionRepairs[kind] {
        case .resetting:
            return (tr("正在重置", "Resetting"), P.ink2, P.quiet)
        case .awaitingGrant:
            return (tr("待核实", "Unconfirmed"), P.hold, P.warning)
        case .failed:
            return (tr("重置失败", "Reset failed"), P.danger, P.negative)
        case .manual, .checked:
            return (tr("未生效", "Not active"), P.hold, P.warning)
        case .cancelled, nil:
            return (tr("未授权", "Not granted"), P.hold, P.warning)
        }
    }

    private func openSettings(for kind: PermissionKind) {
        guard !preview else { return }
        switch kind {
        case .accessibility:
            PermissionsModel.open(kind.settingsPane)
            state.showPermissionGuide(.accessibility, false)
        case .screenRecording:
            state.openScreenRecordingSettings()
            state.showPermissionGuide(.screenRecording, false)
        case .microphone:
            PermissionsModel.open(kind.settingsPane)
        }
    }

    private func stepRow<Action: View>(number: String, title: String, @ViewBuilder action: () -> Action) -> some View {
        HStack(spacing: 12) {
            Text(number)
                .font(.system(size: 11, weight: .bold, design: .rounded))
                .foregroundStyle(P.accent)
                .frame(width: 22, height: 22)
                .background(P.tint, in: Circle())
                .accessibilityHidden(true)
            Text(title)
                .font(T.headline)
                .foregroundStyle(P.ink)
                .fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 8)
            action()
        }
        .padding(.horizontal, 16)
        .padding(.vertical, 12)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack(spacing: 12) {
                Text(tr("权限排查与修复", "Permission troubleshooting"))
                    .font(T.title)
                    .foregroundStyle(P.ink)
                Spacer(minLength: 8)
                Button(tr("完成", "Done"), action: close)
                    .buttonStyle(SeedSecondaryButton())
                    .keyboardShortcut(.cancelAction)
            }
            SeedInsetDivider()

            if !affected.isEmpty {
                VStack(alignment: .leading, spacing: 8) {
                    SeedFormCaption(tr("当前异常权限", "Permissions needing attention")).padding(.leading, 4)
                    SeedCard(padding: 0) {
                        VStack(spacing: 0) {
                            ForEach(Array(affected.enumerated()), id: \.element) { idx, kind in
                                if idx > 0 { SeedInsetDivider(leading: 16) }
                                let badge = repairBadge(for: kind)
                                let name = kind.displayName()
                                let canReset = state.permissionRepairs[kind]?.canReset != false
                                HStack(spacing: 10) {
                                    Text(name).font(T.headline).foregroundStyle(P.ink)
                                    Spacer(minLength: 8)
                                    StatusTag(text: badge.text, color: badge.color, pillFill: badge.fill)
                                    if canReset {
                                        Button(tr("重置旧记录", "Reset")) {
                                            guard !preview else { return }
                                            state.repairPermission(kind)
                                        }
                                        .buttonStyle(SeedActionLink())
                                        .obControl(tr("重置\(name)旧权限", "Reset stale \(name) permission"),
                                                   hint: tr("清除 StarDive 的旧权限记录并打开系统设置。", "Clears this stale entry and opens System Settings."))
                                    }
                                    Button(tr("系统设置", "Settings")) {
                                        openSettings(for: kind)
                                    }
                                    .buttonStyle(SeedSecondaryButton())
                                    .obControl(tr("打开\(name)系统设置", "Open \(name) System Settings"),
                                               hint: tr("打开系统设置对应页面并显示拖拽引导。", "Opens the matching System Settings pane with the drag guide."))
                                }
                                .padding(.horizontal, 16)
                                .padding(.vertical, 12)
                            }
                        }
                    }
                }
                .disabled(state.resettingPermission)
            }

            VStack(alignment: .leading, spacing: 8) {
                SeedFormCaption(tr("按顺序替换旧条目", "Replace stale entry")).padding(.leading, 4)
                SeedCard(padding: 0) {
                    VStack(spacing: 0) {
                        stepRow(number: "1", title: tr("定位当前应用位置", "Locate this copy")) {
                            Button {
                                guard !preview else { return }
                                PermissionActions.revealAppInFinder()
                            } label: {
                                Text(tr("在访达中显示", "Reveal in Finder")).frame(minWidth: 86)
                            }
                            .buttonStyle(SeedSecondaryButton())
                            .obControl(tr("在访达中显示 StarDive", "Reveal StarDive in Finder"),
                                       hint: tr("打开访达并选中当前运行的 StarDive 应用。", "Opens Finder with the running StarDive app selected."))
                        }
                        SeedInsetDivider(leading: 50)
                        stepRow(number: "2", title: tr("点「−」移除旧项后拖入当前应用", "Remove old item with − and drag in")) {
                            Button {
                                openSettings(for: primaryKind)
                            } label: {
                                Text(tr("打开系统设置", "Open Settings")).frame(minWidth: 86)
                            }
                            .buttonStyle(SeedSecondaryButton())
                            .obControl(tr("打开系统设置替换旧权限", "Open System Settings to replace stale entry"),
                                       hint: tr("打开系统隐私权限列表并弹出拖拽引导条。", "Opens System Settings with the floating drag guide."))
                        }
                        SeedInsetDivider(leading: 50)
                        stepRow(number: "3", title: tr("重启应用刷新系统授权", "Restart to apply access")) {
                            Button {
                                guard !preview else { return }
                                state.performRelaunch {
                                    state.rememberPermissionRepairs(restarting: true)
                                    restartFailed = !AppInstallLifecycle.relaunch(at: Bundle.main.bundleURL)
                                }
                            } label: {
                                Text(tr("重启并检查", "Restart & check")).frame(minWidth: 78)
                            }
                            .disabled(state.recordingOrSaving)
                            .buttonStyle(SeedPrimaryButton())
                            .obControl(tr("重启 StarDive 并检查权限", "Restart StarDive and check permissions"),
                                       hint: tr("退出并重新打开当前应用，检查权限是否生效。", "Quits and reopens this copy of StarDive to check access."))
                        }
                    }
                }
            }
            .disabled(state.resettingPermission)

            if restartFailed {
                SeedCard(padding: 10, fill: P.negative, border: P.danger.opacity(0.32)) {
                    Label(tr("无法自动重启，请手动退出并重开。", "Restart failed. Quit and reopen StarDive manually."),
                          systemImage: "exclamationmark.triangle.fill")
                        .font(T.callout.weight(.medium))
                        .foregroundStyle(P.danger)
                }
            }
        }
        .padding(20)
        .frame(width: 480)
        .background(P.surface)
        .font(T.body)
        .foregroundStyle(P.ink)
    }
}
