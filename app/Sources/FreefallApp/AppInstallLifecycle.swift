import AppKit
import CoreServices
import Foundation
import FreefallCore

/// Launch-time guard against two common macOS permission traps:
/// 1. Running StarDive directly from a read-only DMG, App Translocation, or Downloads
///    instead of `/Applications`, which breaks stable TCC permission binding.
/// 2. Running two copies of StarDive from different paths at the same time (same bundle ID,
///    different signatures/locations), which causes System Settings switches to look "on"
///    while the active process remains untrusted.
@MainActor
enum AppInstallLifecycle {
    enum LaunchDecision: Equatable {
        case continueLaunch
        case terminateNow
    }

    private(set) static var isMoving = false
    private static var progressPanel: NSPanel?

    private static var applicationsDir: String { "/Applications" }

    private static var userApplicationsDir: String? {
        FileManager.default.urls(for: .applicationDirectory, in: .userDomainMask).first?.path
    }

    private static func isReadOnlyVolume(_ url: URL) -> Bool {
        (try? url.resourceValues(forKeys: [.volumeIsReadOnlyKey]))?.volumeIsReadOnly == true
    }

    private static var isDebugBuild: Bool {
        #if DEBUG
        return true
        #else
        return false
        #endif
    }

    static func currentInstallStatus(promptForDeveloperBuilds: Bool = false) -> AppInstallGuard.InstallStatus {
        let bundleURL = Bundle.main.bundleURL
        let fm = FileManager.default
        return AppInstallGuard.evaluateInstall(
            bundlePath: bundleURL.path,
            applicationsDir: applicationsDir,
            userApplicationsDir: userApplicationsDir,
            applicationsWritable: fm.isWritableFile(atPath: applicationsDir),
            isReadOnlyVolume: isReadOnlyVolume(bundleURL),
            isDebugBuild: isDebugBuild,
            promptForDeveloperBuilds: promptForDeveloperBuilds
        )
    }

    static func currentRunningConflict() -> AppInstallGuard.RunningConflict {
        guard let bundleID = Bundle.main.bundleIdentifier, !bundleID.isEmpty else { return .none }
        let peers = NSRunningApplication.runningApplications(withBundleIdentifier: bundleID).map {
            AppInstallGuard.RunningPeer(pid: $0.processIdentifier, bundlePath: $0.bundleURL?.path)
        }
        return AppInstallGuard.evaluateRunningConflict(
            currentPID: ProcessInfo.processInfo.processIdentifier,
            currentBundlePath: Bundle.main.bundleURL.path,
            peers: peers
        )
    }

    /// Runs early in `applicationDidFinishLaunching` before hotkeys, overlays, or the brain start.
    /// Returns `.terminateNow` when an existing copy was activated or this copy is moving to
    /// Applications in the background (invoking `onMoveFailed` if the copy fails).
    static func prepareLaunch(onMoveFailed: @escaping @MainActor () -> Void = {}) -> LaunchDecision {
        // 1. Check duplicate running copies first so two StarDive instances never fight over permissions.
        switch currentRunningConflict() {
        case .none:
            break
        case .sameInstall(let pid):
            if let existing = NSRunningApplication(processIdentifier: pid) {
                existing.activate()
            }
            NSApp.terminate(nil)
            return .terminateNow
        case .differentInstall(let peers):
            let paths = peers.compactMap(\.bundlePath).joined(separator: "\n")
            let info = tr(
                "检测到另一个位置的 StarDive 正在运行，同时运行多个副本会导致系统权限开关失效或反复弹窗。",
                "Another copy of StarDive is running from a different location. Running two copies at once breaks macOS privacy permissions."
            ) + (paths.isEmpty ? "" : "\n\n" + paths)
            let response = presentAlert(
                title: tr("发现正在运行的旧版或重复 StarDive", "Another copy of StarDive is already running"),
                info: info,
                buttons: [tr("关闭旧副本并继续", "Quit other copy and continue"), tr("退出本次打开", "Quit this copy")],
                safeDefault: 0
            )
            if response == .alertFirstButtonReturn {
                terminatePeers(peers)
            } else {
                NSApp.terminate(nil)
                return .terminateNow
            }
        }

        // 2. Offer to move the app into Applications if launched from a DMG, translocation, or Downloads.
        if case .needsMoveToApplications(let reason, let targetPath) = currentInstallStatus() {
            let reasonText: String
            switch reason {
            case .diskImage:
                reasonText = tr(
                    "当前正从磁盘映像（DMG）中直接运行。移入「应用程序」可覆盖旧版本，避免权限反复失效。",
                    "StarDive is running directly from a disk image. Moving it to Applications replaces any older copy and keeps macOS permissions working."
                )
            case .translocated:
                reasonText = tr(
                    "当前正处于系统临时隔离路径。移入「应用程序」可覆盖旧版本，避免权限开关勾不上或重启失效。",
                    "macOS launched StarDive from a temporary translocated path. Move it to Applications so permissions stick across launches."
                )
            case .outsideApplications:
                reasonText = tr(
                    "建议将 StarDive 移到「应用程序」文件夹再运行，自动替换旧版本，避免多个副本造成系统权限冲突。",
                    "Move StarDive to your Applications folder so it replaces any older copy and avoids duplicate-app permission conflicts."
                )
            }
            let response = presentAlert(
                title: tr("移到「应用程序」文件夹？", "Move StarDive to Applications?"),
                info: reasonText,
                buttons: [tr("移到应用程序并重启", "Move to Applications & Relaunch"), tr("暂不", "Not Now")],
                safeDefault: 0
            )
            if response == .alertFirstButtonReturn {
                if moveToApplicationsAndRelaunch(targetPath: targetPath, onFailure: onMoveFailed) {
                    return .terminateNow
                }
            }
        }

        // 3. Refresh LaunchServices when running from Applications so replacing an
        // older build (including pre-0.0.15 LSUIElement builds or a mounted DMG)
        // updates Dock/Applications visibility and TCC's canonical bundle record.
        registerRunningBundleIfInstalled()

        return .continueLaunch
    }

    static func registerRunningBundleIfInstalled() {
        let bundleURL = Bundle.main.bundleURL
        guard AppInstallGuard.shouldRegisterRunningBundle(
            bundlePath: bundleURL.path,
            applicationsDir: applicationsDir,
            userApplicationsDir: userApplicationsDir
        ) else { return }
        DispatchQueue.global(qos: .utility).async {
            LSRegisterURL(bundleURL as CFURL, true)
        }
    }

    @discardableResult
    static func terminateOtherCopies() -> Int {
        guard case .differentInstall(let peers) = currentRunningConflict() else { return 0 }
        return terminatePeers(peers)
    }

    @discardableResult
    private static func terminatePeers(_ peers: [AppInstallGuard.RunningPeer]) -> Int {
        var stopped = 0
        var running: [NSRunningApplication] = []
        for peer in peers {
            if let app = NSRunningApplication(processIdentifier: peer.pid), !app.isTerminated {
                app.terminate()
                running.append(app)
            }
        }
        let deadline = Date().addingTimeInterval(2.0)
        while Date() < deadline && running.contains(where: { !$0.isTerminated }) {
            RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(0.05))
        }
        for app in running {
            if !app.isTerminated { _ = app.forceTerminate() }
            if app.isTerminated { stopped += 1 }
        }
        return stopped
    }

    /// Safely copies the running bundle to `targetPath` on a background queue
    /// (trashing any older copy there only after the copy succeeds), removes
    /// quarantine attributes, registers it with LaunchServices, and relaunches
    /// without blocking the main RunLoop.
    @discardableResult
    static func moveToApplicationsAndRelaunch(targetPath: String, onFailure: (@MainActor () -> Void)? = nil) -> Bool {
        guard !isMoving else { return true }
        let sourceURL = Bundle.main.bundleURL
        let targetURL = URL(fileURLWithPath: targetPath)
        let targetDir = targetURL.deletingLastPathComponent()

        guard AppInstallGuard.normalizedPath(sourceURL.path) != AppInstallGuard.normalizedPath(targetURL.path) else {
            return false
        }

        // Stop any older copy currently running from the destination path before swapping it out.
        if let bundleID = Bundle.main.bundleIdentifier {
            let targetNorm = AppInstallGuard.normalizedPath(targetURL.path)
            let blocking = NSRunningApplication.runningApplications(withBundleIdentifier: bundleID).compactMap { app -> AppInstallGuard.RunningPeer? in
                guard app.processIdentifier != ProcessInfo.processInfo.processIdentifier,
                      let path = app.bundleURL?.path,
                      AppInstallGuard.normalizedPath(path) == targetNorm else { return nil }
                return AppInstallGuard.RunningPeer(pid: app.processIdentifier, bundlePath: path)
            }
            if !blocking.isEmpty { terminatePeers(blocking) }
        }

        isMoving = true
        showMoveProgress()
        let readOnlySource = isReadOnlyVolume(sourceURL)
        let stagingURL = targetDir.appendingPathComponent(".StarDive-install-\(UUID().uuidString.prefix(8)).app")

        DispatchQueue.global(qos: .userInitiated).async {
            let fm = FileManager.default
            do {
                try fm.createDirectory(at: targetDir, withIntermediateDirectories: true)
                if fm.fileExists(atPath: stagingURL.path) { try fm.removeItem(at: stagingURL) }
                try fm.copyItem(at: sourceURL, to: stagingURL)

                if fm.fileExists(atPath: targetURL.path) {
                    try fm.trashItem(at: targetURL, resultingItemURL: nil)
                }
                try fm.moveItem(at: stagingURL, to: targetURL)
            } catch {
                try? fm.removeItem(at: stagingURL)
                let message = error.localizedDescription
                DispatchQueue.main.async {
                    hideMoveProgress()
                    isMoving = false
                    _ = presentAlert(
                        title: tr("无法移到「应用程序」", "Could not move StarDive to Applications"),
                        info: tr(
                            "请手动退出 StarDive，将它拖入「应用程序」文件夹后再打开。\n\n\(message)",
                            "Quit StarDive, drag it into Applications manually, then open it from there.\n\n\(message)"
                        ),
                        buttons: [tr("好", "OK")]
                    )
                    onFailure?()
                }
                return
            }

            clearQuarantine(at: targetURL)
            LSRegisterURL(targetURL as CFURL, true)

            if AppInstallGuard.shouldTrashSourceAfterInstall(
                sourcePath: sourceURL.path,
                targetPath: targetURL.path,
                isReadOnlyVolume: readOnlySource
            ) {
                try? fm.trashItem(at: sourceURL, resultingItemURL: nil)
            }

            DispatchQueue.main.async {
                hideMoveProgress()
                isMoving = false
                relaunch(at: targetURL)
            }
        }
        return true
    }

    private static func showMoveProgress() {
        hideMoveProgress()
        let panel = NSPanel(
            contentRect: NSRect(x: 0, y: 0, width: 320, height: 84),
            styleMask: [.titled],
            backing: .buffered,
            defer: false
        )
        panel.title = "StarDive"
        panel.level = .floating
        panel.isReleasedWhenClosed = false
        panel.collectionBehavior.insert([.moveToActiveSpace, .fullScreenAuxiliary])

        let content = NSView(frame: panel.contentRect(forFrameRect: panel.frame))
        let spinner = NSProgressIndicator()
        spinner.style = .spinning
        spinner.controlSize = .regular
        spinner.translatesAutoresizingMaskIntoConstraints = false
        spinner.startAnimation(nil)

        let label = NSTextField(labelWithString: tr("正在将 StarDive 移到「应用程序」…", "Moving StarDive to Applications…"))
        label.font = NSFont.systemFont(ofSize: 13)
        label.translatesAutoresizingMaskIntoConstraints = false

        content.addSubview(spinner)
        content.addSubview(label)
        NSLayoutConstraint.activate([
            spinner.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 20),
            spinner.centerYAnchor.constraint(equalTo: content.centerYAnchor),
            label.leadingAnchor.constraint(equalTo: spinner.trailingAnchor, constant: 12),
            label.trailingAnchor.constraint(lessThanOrEqualTo: content.trailingAnchor, constant: -20),
            label.centerYAnchor.constraint(equalTo: content.centerYAnchor),
        ])
        panel.contentView = content
        panel.center()
        NSApp.activate(ignoringOtherApps: true)
        panel.makeKeyAndOrderFront(nil)
        progressPanel = panel
    }

    private static func hideMoveProgress() {
        progressPanel?.orderOut(nil)
        progressPanel = nil
    }

    nonisolated private static func clearQuarantine(at url: URL) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/xattr")
        p.arguments = ["-dr", "com.apple.quarantine", url.path]
        p.standardOutput = FileHandle.nullDevice
        p.standardError = FileHandle.nullDevice
        try? p.run()
        p.waitUntilExit()
    }

    /// Wait for this process to exit so the duplicate-install guard does not
    /// redirect the new instance back to the process with the old grants.
    @discardableResult
    static func relaunch(at url: URL) -> Bool {
        guard url.pathExtension == "app", FileManager.default.fileExists(atPath: url.path) else { return false }
        LSRegisterURL(url as CFURL, true)
        let p = Process()
        p.executableURL = URL(fileURLWithPath: "/bin/sh")
        p.arguments = [
            "-c",
            "while kill -0 \"$1\" 2>/dev/null; do sleep 0.2; done; /usr/bin/open -n \"$2\"",
            "sh",
            String(ProcessInfo.processInfo.processIdentifier),
            url.path,
        ]
        do { try p.run() } catch { return false }
        NSApp.terminate(nil)
        return true
    }

    @discardableResult
    private static func presentAlert(title: String, info: String, buttons: [String], safeDefault: Int? = nil) -> NSApplication.ModalResponse {
        NSApp.activate(ignoringOtherApps: true)
        let a = NSAlert()
        a.icon = NSApp.applicationIconImage
        a.messageText = title
        a.informativeText = info
        for b in buttons { a.addButton(withTitle: b) }
        if let i = safeDefault, a.buttons.indices.contains(i) {
            for b in a.buttons { b.keyEquivalent = "" }
            a.buttons[i].keyEquivalent = "\r"
            a.window.initialFirstResponder = a.buttons[i]
        }
        return a.runModal()
    }
}
