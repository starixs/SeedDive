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

    private var activeSummary: (text: String, color: Color)? {
        if state.resettingPermission {
            return (tr("正在重置权限…", "Resetting permission…"), P.ink2)
        }
        if state.screenCaptureRefused {
            return (tr("录屏权限未生效", "Screen Recording not active"), P.hold)
        }
        for kind in missing {
            switch state.permissionRepairs[kind] {
            case .awaitingGrant:
                return (tr("「\(kind.displayName())」待核实", "\(kind.displayName()) unconfirmed"), P.hold)
            case .failed:
                return (tr("「\(kind.displayName())」重置失败", "Couldn’t reset \(kind.displayName())"), P.danger)
            case .manual:
                return (tr("重启后「\(kind.displayName())」仍未生效", "\(kind.displayName()) still inactive after restart"), P.hold)
            default:
                continue
            }
        }
        return nil
    }

    var body: some View {
        if !missing.isEmpty || state.screenCaptureRefused {
            HStack(spacing: 10) {
                if let summary = activeSummary {
                    StatusTag(text: summary.text, color: summary.color)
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

/// Dedicated sub-window sheet for troubleshooting stale or non-responsive macOS
/// permissions (version/path check, numbered steps, restart, Finder reveal, reset).
struct PermissionRepairSheet: View {
    @ObservedObject var state: AppState
    let missing: [PermissionKind]
    var close: () -> Void = {}
    @Environment(\.onboardingStatic) private var preview
    @ViewState private var restartFailed = false

    /// One instruction per step, even if both services need that step.
    private func names(at step: PermissionRepair) -> String? {
        let names = missing.filter { state.permissionRepairs[$0] == step }.map { $0.displayName() }
        return names.isEmpty ? nil : names.joined(separator: tr("」和「", " and "))
    }

    private var showScreenHelp: Bool {
        state.screenCaptureRefused || missing.contains(.screenRecording)
    }

    @ViewBuilder private var guidance: some View {
        let path = preview ? "/Applications/StarDive.app" : (Bundle.main.bundlePath as NSString).abbreviatingWithTildeInPath
        Text(verbatim: "StarDive \(StarDive.version)  ·  \(path)")
            .font(T.mono).foregroundStyle(P.ink2).textSelection(.enabled)
            .fixedSize(horizontal: false, vertical: true)

        if showScreenHelp {
            PreferenceHint(tr("开关已打开但仍提示未授权？通常是列表里保留了旧版本条目，请按以下步骤更新：",
                              "Switch already on but still prompting? System Settings may hold an older copy:"), color: P.hold)
            PreferenceHint(tr("1. 退出其他副本并弹出安装镜像，点下方「在访达中显示」确认当前应用位置。\n2. 在系统设置对应列表中选中旧的 StarDive，点「−」移除。\n3. 重新拖入或点「+」添加当前应用，打开开关后按提示重启。",
                              "1. Quit other copies and eject any installer. Reveal this copy in Finder.\n2. In System Settings, select any older StarDive entry and click −.\n3. Drag or add this copy with +, turn it on and restart if prompted."))
        } else if missing.contains(where: { state.permissionRepairs[$0] == nil }) {
            PreferenceHint(tr("开关已打开但未生效？可先重启检查；若是升级后失效，再单独重置对应权限并重新添加。",
                              "Already switched on? Restart StarDive first, or reset only the affected permission and add this copy again."))
        }

        if !showScreenHelp, let name = names(at: .checked) {
            PreferenceHint(tr("如果「\(name)」开关已打开，请重置旧记录后重新授权。",
                              "If \(name) is already switched on, reset its stale entry and allow this copy."))
        }
        if let name = names(at: .resetting) {
            PreferenceHint(tr("正在重置「\(name)」…", "Resetting \(name)…"))
        }
        if let name = names(at: .awaitingGrant) {
            PreferenceHint(tr("已重置「\(name)」。请在系统设置中重新添加并打开开关，必要时重启应用。",
                              "Cleared the old entry for \(name). Re-add and turn on StarDive in System Settings, then restart if needed."), color: P.hold)
        }
        if let name = names(at: .cancelled) {
            PreferenceHint(tr("已取消重置「\(name)」。", "Cancelled the reset for \(name)."))
        }
        let failed = names(at: .failed)
        let manual = names(at: .manual)
        if failed != nil || manual != nil {
            let failure = failed.map { tr("未能重置「\($0)」。", "Couldn’t reset \($0). ") } ?? ""
            let recheck = manual.map { tr("重启后「\($0)」仍未生效。", "StarDive still can’t use \($0) after restart. ") } ?? ""
            if !showScreenHelp || state.permissionRepairs[.accessibility] == .manual || state.permissionRepairs[.accessibility] == .failed {
                PreferenceHint(failure + recheck + tr("请在系统设置中点「−」移除旧条目，再重新拖入当前 StarDive。",
                                                      "Remove the old entry with − in System Settings, then drag this copy back in."), color: P.hold)
            } else if failed != nil {
                PreferenceHint(failure, color: P.danger)
            }
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 14) {
            HStack {
                Text(tr("权限排查与修复", "Permission troubleshooting"))
                    .font(.system(size: 16, weight: .semibold))
                    .foregroundStyle(P.ink)
                Spacer()
                Button(tr("完成", "Done"), action: close)
                    .buttonStyle(SeedSecondaryButton())
                    .keyboardShortcut(.cancelAction)
            }
            Divider()
            VStack(alignment: .leading, spacing: 10) {
                guidance
            }
            Divider()
            VStack(alignment: .leading, spacing: 10) {
                HStack(spacing: 12) {
                    Button(tr("重启 StarDive 并检查", "Restart and check")) {
                        guard !preview else { return }
                        state.rememberPermissionRepairs(restarting: true)
                        restartFailed = !AppInstallLifecycle.relaunch(at: Bundle.main.bundleURL)
                    }
                    .buttonStyle(SeedPrimaryButton())
                    .obControl(tr("重启 StarDive 并检查权限", "Restart StarDive and check permissions"),
                               hint: tr("退出并重新打开当前应用，检查权限是否生效。", "Quits and reopens this copy of StarDive to check access."))
                    Button(tr("在访达中显示 StarDive", "Reveal StarDive in Finder")) {
                        guard !preview else { return }
                        PermissionActions.revealAppInFinder()
                    }
                    .buttonStyle(SeedSecondaryButton())
                    .obControl(tr("在访达中显示 StarDive", "Reveal StarDive in Finder"),
                               hint: tr("打开访达并定位当前运行的 StarDive 应用。", "Opens Finder with the running StarDive app selected."))
                }
                let resettable = missing.filter { state.permissionRepairs[$0]?.canReset != false }
                if !resettable.isEmpty {
                    HStack(spacing: 16) {
                        ForEach(resettable, id: \.self) { kind in
                            let name = kind.displayName()
                            Button(tr("重置「\(name)」旧记录", "Reset \(name)")) {
                                guard !preview else { return }
                                state.repairPermission(kind)
                            }
                            .buttonStyle(SeedActionLink())
                            .obControl(tr("重置\(name)旧权限", "Reset stale \(name) permission"),
                                       hint: tr("只清除 StarDive 的这项权限记录，并打开对应的系统设置。", "Clears only this StarDive permission and opens its settings."))
                        }
                    }
                }
                if restartFailed {
                    PreferenceHint(tr("无法自动重启，请手动退出并重新打开 StarDive。", "Please quit and reopen StarDive manually."), color: P.danger)
                }
            }
            .disabled(state.resettingPermission)
        }
        .padding(20)
        .frame(width: 470)
        .background(P.surface)
        .font(T.body)
        .foregroundStyle(P.ink)
    }
}
