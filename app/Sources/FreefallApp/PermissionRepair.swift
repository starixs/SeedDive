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

struct PermissionRepairControls: View {
    @ObservedObject var state: AppState
    let missing: [PermissionKind]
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
        if showScreenHelp {
            let path = preview ? "/Applications/StarDive.app" : (Bundle.main.bundlePath as NSString).abbreviatingWithTildeInPath
            Text(verbatim: "StarDive \(StarDive.version)  ·  \(path)")
                .font(T.callout).foregroundStyle(P.ink2).textSelection(.enabled)
                .fixedSize(horizontal: false, vertical: true)
            PreferenceHint(tr("请在「录屏与系统录音」中打开 StarDive。开关已打开却仍弹窗？请重新添加当前应用。",
                              "Turn on StarDive in Screen & System Audio Recording. If it’s already on and the prompt returns, add this copy again."), color: P.hold)
            PreferenceHint(tr("1. 退出其他副本，弹出安装镜像。在访达中核对当前应用。\n2. 打开录屏的系统设置。如果有旧的 StarDive，选中后点「−」移除。\n3. 点「+」添加访达中显示的这份应用，打开开关，按系统提示重启。",
                              "1. Quit other copies and eject the installer. Reveal this copy in Finder.\n2. In Screen Recording settings, select the old StarDive entry if present and click −.\n3. Click + to add this copy, turn it on and restart if prompted."))
        }
        if !showScreenHelp && missing.contains(where: { state.permissionRepairs[$0] == nil }) {
            PreferenceHint(tr("开关已打开？请先重启 StarDive 检查权限。升级后仍未生效时，再单独重置对应权限。",
                              "Already switched on? Restart StarDive first. If access still fails after an update, reset only the affected permission."))
        }
        if !showScreenHelp, let name = names(at: .checked) {
            PreferenceHint(tr("如果「\(name)」开关已打开，请重置对应的旧记录，再为当前版本授权。",
                              "If StarDive is already enabled under \(name), reset that entry and allow this copy of StarDive."))
        }
        if let name = names(at: .resetting) {
            PreferenceHint(tr("正在重置「\(name)」…", "Resetting \(name)…"))
        }
        if let name = names(at: .awaitingGrant) {
            PreferenceHint(tr("已重置「\(name)」。请在系统设置中打开 StarDive 开关，再重启应用。若列表中没有 StarDive，用「+」添加访达中显示的这份应用。",
                              "Cleared the old entry for \(name). Turn on StarDive in System Settings, then restart the app. If it’s missing, use + to add the copy shown in Finder."), color: P.hold)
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
                PreferenceHint(failure + recheck + tr("请在系统设置中用「−」移除旧条目，再用「+」添加访达中显示的这份 StarDive，开启后重启。",
                                                      "Remove the old entry with − in System Settings. Use + to add the copy shown in Finder, turn it on and restart StarDive."), color: P.hold)
            } else if failed != nil {
                PreferenceHint(failure, color: P.danger)
            }
        }
    }

    var body: some View {
        if !missing.isEmpty || state.screenCaptureRefused {
            VStack(alignment: .leading, spacing: 9) {
                guidance
                HStack(spacing: 14) {
                    Button(tr("重启 StarDive 并检查", "Restart and check")) {
                        guard !preview else { return }
                        state.rememberPermissionRepairs(restarting: true)
                        restartFailed = !AppInstallLifecycle.relaunch(at: Bundle.main.bundleURL)
                    }
                    .buttonStyle(SeedSecondaryButton())
                    .obControl(tr("重启 StarDive 并检查权限", "Restart StarDive and check permissions"),
                               hint: tr("退出并重新打开当前应用，检查权限是否生效。", "Quits and reopens this copy of StarDive to check access."))
                    Button(tr("在访达中显示 StarDive", "Reveal StarDive in Finder")) {
                        guard !preview else { return }
                        PermissionActions.revealAppInFinder()
                    }
                    .buttonStyle(SeedActionLink())
                    .obControl(tr("在访达中显示 StarDive", "Reveal StarDive in Finder"),
                               hint: tr("打开访达并定位当前运行的 StarDive 应用。", "Opens Finder with the running StarDive app selected."))
                }
                let resettable = missing.filter { state.permissionRepairs[$0]?.canReset != false }
                if !resettable.isEmpty {
                    HStack(spacing: 16) {
                        ForEach(resettable, id: \.self) { kind in
                            let name = kind.displayName()
                            Button(tr("重置「\(name)」", "Reset \(name)")) {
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
                    PreferenceHint(tr("无法自动重启，请退出并重新打开 StarDive。", "Please quit and reopen StarDive manually."), color: P.danger)
                }
            }
            .disabled(state.resettingPermission)
        }
    }
}
