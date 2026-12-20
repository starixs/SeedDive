import AppKit
import AVFoundation
import CoreServices
import Foundation
import FreefallCore

/// Opens macOS System Settings reliably to the requested privacy pane, registers the current app bundle,
/// resets stale TCC entries for SeedDive alone, and reveals the active bundle in Finder when needed.
enum PermissionActions {
    private static let workQueue = DispatchQueue(label: "com.starixs.SeedDive.permission-recovery", qos: .userInitiated)
    private static let stateLock = NSLock()
    private static var promptedAccessibilityInProcess = false

    private static func markAccessibilityPrompted(_ value: Bool) -> Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        let previous = promptedAccessibilityInProcess
        promptedAccessibilityInProcess = value
        return previous
    }

    /// Registers the running `.app` with LaunchServices so macOS and `tccutil` recognize this path.
    static func registerCurrentBundle() {
        let url = Bundle.main.bundleURL
        guard url.path.hasSuffix(".app") else { return }
        LSRegisterURL(url as CFURL, true)
    }

    /// Opens the target Privacy & Security sub-pane and brings System Settings to the foreground.
    /// - Parameter forcePrompt: When true (e.g. right after resetting TCC), always re-triggers the system
    ///   registration prompt so macOS re-inserts the current bundle into the privacy list.
    static func openSettings(for pane: String, forcePrompt: Bool = false) {
        registerCurrentBundle()
        var triggeredPrompt = false
        switch pane {
        case "Privacy_Microphone":
            if AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined {
                AVCaptureDevice.requestAccess(for: .audio) { _ in }
                return
            }
        case "Privacy_ScreenCapture":
            if !CGPreflightScreenCaptureAccess() {
                _ = CGRequestScreenCaptureAccess()
            }
        case "Privacy_Accessibility":
            if !AXIsProcessTrusted() {
                let alreadyPrompted = markAccessibilityPrompted(true)
                if forcePrompt || !alreadyPrompted {
                    _ = AXIsProcessTrustedWithOptions(["AXTrustedCheckOptionPrompt": true] as CFDictionary)
                    triggeredPrompt = true
                }
            }
        default:
            break
        }

        let openBlock = {
            openSystemSettingsPane(pane)
        }
        if triggeredPrompt {
            // Let macOS register the app before surfacing System Settings so the pane opens cleanly in front.
            DispatchQueue.main.asyncAfter(deadline: .now() + 0.18, execute: openBlock)
        } else {
            DispatchQueue.main.async(execute: openBlock)
        }
    }

    private static func openSystemSettingsPane(_ pane: String) {
        let urls = PermissionRecovery.settingsURLs(for: pane)
        openFirstReachableURL(urls, index: 0)
    }

    private static func openFirstReachableURL(_ urls: [URL], index: Int) {
        guard index < urls.count else { return }
        let url = urls[index]
        let config = NSWorkspace.OpenConfiguration()
        config.activates = true
        NSWorkspace.shared.open(url, configuration: config) { _, error in
            if error != nil {
                DispatchQueue.main.async {
                    openFirstReachableURL(urls, index: index + 1)
                }
            } else {
                DispatchQueue.main.async {
                    activateSystemSettings()
                }
            }
        }
    }

    private static func activateSystemSettings() {
        for app in NSRunningApplication.runningApplications(withBundleIdentifier: "com.apple.systempreferences") {
            app.activate()
        }
    }

    /// Highlights the currently running SeedDive.app in Finder so the user can verify its location or drag it into Settings.
    static func revealAppInFinder() {
        NSWorkspace.shared.activateFileViewerSelecting([Bundle.main.bundleURL])
    }

    /// Resets stale macOS TCC entries for SeedDive only (never global), then re-opens the matching System Settings pane.
    /// Tries non-elevated `tccutil` first and falls back to the standard macOS admin authorization prompt if required.
    static func resetPermissions(
        _ kinds: [PermissionKind],
        bundleID: String? = Bundle.main.bundleIdentifier,
        reopenPane: String? = nil,
        completion: @escaping @MainActor (PermissionRecovery.ResetOutcome) -> Void
    ) {
        guard !kinds.isEmpty else {
            Task { @MainActor in completion(.succeeded(usedAdminPrompt: false)) }
            return
        }
        guard let id = bundleID, PermissionRecovery.isSafeBundleIdentifier(id) else {
            Task { @MainActor in completion(.invalidBundleID) }
            return
        }

        workQueue.async {
            registerCurrentBundle()

            var directAllSucceeded = true
            var lastError = ""
            for kind in kinds {
                guard let args = PermissionRecovery.tccutilArguments(for: kind, bundleID: id) else {
                    Task { @MainActor in completion(.invalidBundleID) }
                    return
                }
                let result = runProcess(executable: "/usr/bin/tccutil", arguments: args)
                if result.exitCode != 0 {
                    directAllSucceeded = false
                    lastError = result.stderr.trimmingCharacters(in: .whitespacesAndNewlines)
                    break
                }
            }

            let outcome: PermissionRecovery.ResetOutcome
            if directAllSucceeded {
                outcome = .succeeded(usedAdminPrompt: false)
            } else if let script = PermissionRecovery.adminResetAppleScript(for: kinds, bundleID: id) {
                let adminResult = runProcess(executable: "/usr/bin/osascript", arguments: ["-e", script])
                if adminResult.exitCode == 0 {
                    outcome = .succeeded(usedAdminPrompt: true)
                } else if PermissionRecovery.isUserCancelled(exitCode: adminResult.exitCode, stderr: adminResult.stderr) {
                    outcome = .cancelled
                } else {
                    let msg = adminResult.stderr.trimmingCharacters(in: .whitespacesAndNewlines)
                    outcome = .failed(msg.isEmpty ? lastError : msg)
                }
            } else {
                outcome = .failed(lastError)
            }

            Task { @MainActor in
                if case .succeeded = outcome {
                    if kinds.contains(.accessibility) {
                        _ = markAccessibilityPrompted(false)
                    }
                    let targetPane = reopenPane ?? kinds[0].settingsPane
                    openSettings(for: targetPane, forcePrompt: true)
                }
                completion(outcome)
            }
        }
    }

    private static func runProcess(executable: String, arguments: [String]) -> (exitCode: Int32, stderr: String) {
        let p = Process()
        p.executableURL = URL(fileURLWithPath: executable)
        p.arguments = arguments
        p.standardOutput = FileHandle.nullDevice
        let err = Pipe()
        p.standardError = err
        do {
            try p.run()
        } catch {
            return (-1, error.localizedDescription)
        }
        let data = err.fileHandleForReading.readDataToEndOfFile()
        p.waitUntilExit()
        return (p.terminationStatus, String(data: data, encoding: .utf8) ?? "")
    }
}
